// Blue-Handed ESP32 scanning node (final firmware).
//
// Flow (report 6.2.1 ESP32):
//   init passive BLE sniffer -> init ESP-NOW ->
//   loop: scan for scanSeconds, keep devices with RSSI >= threshold,
//         send JSON batches {"t":"scan", node, seq, devices[]} to the central ESP32 over ESP-NOW.
//
// The node also:
//   - sends a heartbeat {"t":"status", ...} every 10 s (the server marks a node
//     offline when it stops hearing from it),
//   - listens for the central's beacon {"cfg":{"min_rssi": -85, "scan_seconds": 3}}: it saves
//     the settings in flash (NVS) and learns the central's MAC address from it, then
//     sends unicast (acknowledged, retried) instead of broadcast,
//   - forwards hints the server uses to recognise earphones: service UUIDs,
//     GAP appearance, manufacturer company id and first data byte.
//
// No Wi-Fi network, no passwords. The only per-board setting is NODE_ID, given by the
// PlatformIO environment: build env "node-1" for board 1, "node-2" for board 2, ...

#include <Arduino.h>
#include <ArduinoJson.h>
#include <BLEAdvertisedDevice.h>
#include <BLEDevice.h>
#include <BLEScan.h>
#include <Preferences.h>

#include <atomic>
#include <map>
#include <string>
#include <vector>

#include "espnow_link.h"

#ifndef NODE_ID
#error "NODE_ID is set by the PlatformIO environment: build node-1, node-2, ... not this file alone"
#endif

static const char* FW_VERSION = "2.0.0";
static const size_t MAX_MSG = 1400;     // ESP-NOW v2 carries up to 1470 bytes per packet
static const uint32_t HEARTBEAT_MS = 10000;
static const size_t MAX_TRACKED = 150;  // protects RAM in a crowded room
static const size_t MAX_NAME = 29;      // keeps one device well inside one packet

// Runtime settings (changed from the dashboard, sent by the central, stored in NVS).
static int minRssi = -90;
static int scanSeconds = 3;

// The central's MAC address: broadcast until its beacon has been heard.
static uint8_t central[6] = {0xff, 0xff, 0xff, 0xff, 0xff, 0xff};
static bool haveCentral = false;

// Beacon handed from the ESP-NOW callback (Wi-Fi task) to loop().
static char beacon[256];
static uint8_t beaconFrom[6];
static volatile bool beaconPending = false;
static std::atomic<uint32_t> txFail{0};

Preferences prefs;
BLEScan* scanner = nullptr;

// One entry per MAC seen during the current scan window.
struct Seen {
  int rssiSum = 0;
  int count = 0;
  int rssiMax = -127;
  std::string name;
  bool randomAddr = false;
  int appearance = -1;
  int companyId = -1;
  int mfgType = -1;
  std::vector<std::string> uuids;
};

static std::map<std::string, Seen> seen;
static SemaphoreHandle_t seenLock;
static uint32_t seq = 0;
static uint32_t lastHeartbeat = 0;

// ---------------------------------------------------------------- BLE callback
class ScanCallbacks : public BLEAdvertisedDeviceCallbacks {
  void onResult(BLEAdvertisedDevice dev) override {
    int rssi = dev.getRSSI();
    if (rssi < minRssi) return;  // "Ignore device (outside exam zone)"

    std::string mac = dev.getAddress().toString().c_str();
    xSemaphoreTake(seenLock, portMAX_DELAY);
    if (seen.size() >= MAX_TRACKED && seen.find(mac) == seen.end()) {
      xSemaphoreGive(seenLock);
      return;
    }
    Seen& s = seen[mac];
    s.rssiSum += rssi;
    s.count++;
    if (rssi > s.rssiMax) s.rssiMax = rssi;
    if (dev.haveName() && s.name.empty()) s.name = std::string(dev.getName().c_str()).substr(0, MAX_NAME);
    s.randomAddr = dev.getAddressType() == 1;  // 1 = random address (Bluedroid and NimBLE)
    if (dev.haveAppearance()) s.appearance = dev.getAppearance();
    if (dev.haveServiceUUID() && s.uuids.empty()) {
      int n = dev.getServiceUUIDCount();
      for (int i = 0; i < n && i < 4; i++) s.uuids.push_back(dev.getServiceUUID(i).toString().c_str());
    }
    if (dev.haveManufacturerData() && s.companyId < 0) {
      auto md = dev.getManufacturerData();
      if (md.length() >= 2) s.companyId = (uint8_t)md[0] | ((uint8_t)md[1] << 8);
      if (md.length() >= 3) s.mfgType = (uint8_t)md[2];
    }
    xSemaphoreGive(seenLock);
  }
};

// ---------------------------------------------------------------- settings
void loadSettings() {
  prefs.begin("bluehanded", true);
  minRssi = prefs.getInt("min_rssi", minRssi);
  scanSeconds = prefs.getInt("scan_s", scanSeconds);
  prefs.end();
}

void saveSettings() {
  prefs.begin("bluehanded", false);
  prefs.putInt("min_rssi", minRssi);
  prefs.putInt("scan_s", scanSeconds);
  prefs.end();
}

void applyConfig(JsonObjectConst doc) {
  bool changed = false;
  if (doc["min_rssi"].is<int>()) {
    int v = constrain(doc["min_rssi"].as<int>(), -110, -20);
    changed |= v != minRssi;
    minRssi = v;
  }
  if (doc["scan_seconds"].is<int>()) {
    int v = constrain(doc["scan_seconds"].as<int>(), 1, 30);
    changed |= v != scanSeconds;
    scanSeconds = v;
  }
  if (changed) {
    saveSettings();
    Serial.printf("Config updated: min_rssi=%d scan_seconds=%d\n", minRssi, scanSeconds);
  }
}

// ---------------------------------------------------------------- ESP-NOW
// Runs in the Wi-Fi task: copy the beacon, loop() handles it.
void onRecv(const esp_now_recv_info_t* info, const uint8_t* data, int len) {
  if (beaconPending || len <= 0 || len >= (int)sizeof(beacon) || data[0] != '{') return;
  memcpy(beacon, data, len);
  beacon[len] = 0;
  memcpy(beaconFrom, info->src_addr, 6);
  beaconPending = true;
}

void onSent(const esp_now_send_info_t* info, esp_now_send_status_t status) {
  if (status != ESP_NOW_SEND_SUCCESS) txFail++;
}

void handleBeacon() {
  if (!beaconPending) return;
  JsonDocument doc;
  // Nodes broadcast their scans until they find the central: only the central's beacon has "cfg".
  if (deserializeJson(doc, beacon) || !doc["cfg"].is<JsonObjectConst>()) {
    beaconPending = false;
    return;
  }
  if (!haveCentral || memcmp(beaconFrom, central, 6) != 0) {
    if (haveCentral) esp_now_del_peer(central);
    memcpy(central, beaconFrom, 6);
    espnowAddPeer(central);
    haveCentral = true;
    Serial.printf("Central found: %02x:%02x:%02x:%02x:%02x:%02x\n", central[0], central[1], central[2], central[3],
                  central[4], central[5]);
  }
  applyConfig(doc["cfg"].as<JsonObjectConst>());
  beaconPending = false;
}

void sendDoc(JsonDocument& doc) {
  static char buf[MAX_MSG + 64];
  size_t n = serializeJson(doc, buf, sizeof(buf));
  esp_err_t err = esp_now_send(central, (const uint8_t*)buf, n);
  if (err == ESP_ERR_ESPNOW_NO_MEM) {  // send queue full: wait and retry once
    delay(20);
    err = esp_now_send(central, (const uint8_t*)buf, n);
  }
  if (err != ESP_OK) Serial.printf("ESP-NOW send failed: %s (%u bytes)\n", esp_err_to_name(err), (unsigned)n);
  delay(5);  // pace back-to-back packets
}

void sendStatus() {
  JsonDocument doc;
  doc["t"] = "status";
  doc["node"] = NODE_ID;
  doc["status"] = "online";
  doc["uptime"] = millis() / 1000;
  doc["fw"] = FW_VERSION;
  doc["min_rssi"] = minRssi;
  doc["free_heap"] = ESP.getFreeHeap();
  doc["tx_fail"] = txFail.load();
  sendDoc(doc);
}

// ---------------------------------------------------------------- sending scans
void startBatch(JsonDocument& doc) {
  doc.clear();
  doc["t"] = "scan";
  doc["node"] = NODE_ID;
  doc["seq"] = seq;
  doc["uptime"] = millis() / 1000;
  doc["devices"].to<JsonArray>();
}

void addDevice(JsonDocument& doc, const std::string& mac, const Seen& s) {
  JsonObject o = doc["devices"].as<JsonArray>().add<JsonObject>();
  o["mac"] = mac;
  o["rssi"] = (int)lroundf((float)s.rssiSum / s.count);  // mean RSSI over the window
  o["max"] = s.rssiMax;
  o["n"] = s.count;
  o["addr_type"] = s.randomAddr ? "random" : "public";
  if (!s.name.empty()) o["name"] = s.name;
  if (s.appearance >= 0) o["appearance"] = s.appearance;
  if (s.companyId >= 0) {
    o["company_id"] = s.companyId;
    if (s.mfgType >= 0) o["mfg_type"] = s.mfgType;
  }
  if (!s.uuids.empty()) {
    JsonArray u = o["uuids"].to<JsonArray>();
    for (auto& id : s.uuids) u.add(id);
  }
}

void scanAndSend() {
  xSemaphoreTake(seenLock, portMAX_DELAY);
  seen.clear();
  xSemaphoreGive(seenLock);

  scanner->start(scanSeconds, false);  // blocking; onResult() fills `seen`
  scanner->clearResults();

  std::vector<std::pair<std::string, Seen>> items;
  xSemaphoreTake(seenLock, portMAX_DELAY);
  items.assign(seen.begin(), seen.end());
  xSemaphoreGive(seenLock);

  seq++;
  // Fill each packet up to MAX_MSG bytes. An empty batch still tells the server we are alive.
  JsonDocument doc;
  startBatch(doc);
  for (auto& it : items) {
    addDevice(doc, it.first, it.second);
    JsonArray arr = doc["devices"].as<JsonArray>();
    if (measureJson(doc) > MAX_MSG && arr.size() > 1) {
      arr.remove(arr.size() - 1);
      sendDoc(doc);
      startBatch(doc);
      addDevice(doc, it.first, it.second);
    }
  }
  sendDoc(doc);
  Serial.printf("Scan #%u: %u devices >= %d dBm, %s, %u failed sends\n", (unsigned)seq, (unsigned)items.size(),
                minRssi, haveCentral ? "to central" : "broadcast (no central yet)", (unsigned)txFail.load());
}

// ---------------------------------------------------------------- setup / loop
void setup() {
  Serial.begin(115200);
  delay(500);
  Serial.printf("\n=== Blue-Handed node %s (fw %s) ===\n", NODE_ID, FW_VERSION);

  seenLock = xSemaphoreCreateMutex();
  loadSettings();

  BLEDevice::init("");
  scanner = BLEDevice::getScan();
  scanner->setAdvertisedDeviceCallbacks(new ScanCallbacks(), true);  // true: report every packet
  scanner->setActiveScan(false);  // passive: never transmits scan requests
  scanner->setInterval(100);
  scanner->setWindow(90);         // leave radio time for ESP-NOW

  espnowBegin(onRecv);
  esp_now_register_send_cb(onSent);
  espnowAddPeer(BROADCAST_ADDR);
  Serial.printf("MAC %s, ESP-NOW channel %d, waiting for the central's beacon\n", WiFi.macAddress().c_str(),
                ESPNOW_CHANNEL);
  sendStatus();
}

void loop() {
  handleBeacon();
  scanAndSend();
  handleBeacon();
  if (millis() - lastHeartbeat > HEARTBEAT_MS) {
    lastHeartbeat = millis();
    sendStatus();
  }
}
