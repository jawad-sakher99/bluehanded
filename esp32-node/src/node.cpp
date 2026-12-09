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
//     the settings in flash (NVS) and learns the central's MAC address from it; nothing is
//     sent before a valid beacon, then everything goes unicast (acknowledged, retried),
//   - signs every packet and checks every beacon with the team key (include/link_key.h,
//     format in include/espnow_link.h), so boards without the key are ignored,
//   - forwards hints the server uses to recognise earphones: service UUIDs,
//     GAP appearance, manufacturer company id and first data byte.
//
// No Wi-Fi network. Per board: NODE_ID, from the PlatformIO environment ("node-1" for
// board 1, ...). Same on all boards: the team key in include/link_key.h.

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

static const char* FW_VERSION = "2.1.0";
static const size_t MAX_MSG = 1400;     // + LINK_OVERHEAD; ESP-NOW v2 carries up to 1470 bytes
static const uint32_t REPLACED_CENTRAL_AFTER_MS = 60000;  // accept a lower power-up number only after this silence
static const uint32_t HEARTBEAT_MS = 10000;
static const size_t MAX_TRACKED = 150;  // protects RAM in a crowded room
static const size_t MAX_NAME = 29;      // keeps one device well inside one packet

// Runtime settings (changed from the dashboard, sent by the central, stored in NVS).
static int minRssi = -90;
static int scanSeconds = 3;

// The central, learned from its last valid beacon.
static uint8_t central[6];
static bool haveCentral = false;
static uint32_t centralBoot = 0, centralCounter = 0, lastBeaconMs = 0;

// Latest beacon, handed from the ESP-NOW callback (Wi-Fi task) to loop().
static uint8_t beacon[256];
static size_t beaconLen = 0;
static uint8_t beaconFrom[6];
static bool beaconPending = false;
static portMUX_TYPE beaconMux = portMUX_INITIALIZER_UNLOCKED;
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
// Runs in the Wi-Fi task: keep the newest packet, loop() checks it.
void onRecv(const esp_now_recv_info_t* info, const uint8_t* data, int len) {
  if (len <= 0 || len > (int)sizeof(beacon)) return;
  portENTER_CRITICAL(&beaconMux);
  memcpy(beacon, data, len);
  beaconLen = len;
  memcpy(beaconFrom, info->src_addr, 6);
  beaconPending = true;
  portEXIT_CRITICAL(&beaconMux);
}

void onSent(const esp_now_send_info_t* info, esp_now_send_status_t status) {
  if (status != ESP_NOW_SEND_SUCCESS) txFail++;
}

void handleBeacon() {
  uint8_t buf[sizeof(beacon) + 1];
  uint8_t from[6];
  size_t len;
  portENTER_CRITICAL(&beaconMux);
  bool pending = beaconPending;
  len = beaconLen;
  if (pending) {
    memcpy(buf, beacon, len);
    memcpy(from, beaconFrom, 6);
  }
  beaconPending = false;
  portEXIT_CRITICAL(&beaconMux);
  if (!pending) return;

  size_t payloadLen;
  uint32_t boot, counter;
  if (!linkVerify(from, buf, len, &payloadLen, &boot, &counter)) return;  // not signed by `from` with our key
  // Replay check: power-up number, then beacon number, must go up. So recorded beacons
  // never beat the live central. A lower power-up number is a replaced central board
  // (new flash): taken only after the current one has been silent for a minute.
  bool fresh = !haveCentral || boot > centralBoot || (boot == centralBoot && counter > centralCounter) ||
               (boot < centralBoot && millis() - lastBeaconMs > REPLACED_CENTRAL_AFTER_MS);
  if (!fresh) return;
  buf[payloadLen] = 0;
  JsonDocument doc;
  // Node packets are signed with the same key: only the central's beacon has "cfg".
  if (deserializeJson(doc, (const char*)buf, payloadLen) || !doc["cfg"].is<JsonObjectConst>()) return;

  centralBoot = boot;
  centralCounter = counter;
  lastBeaconMs = millis();
  if (!haveCentral || memcmp(from, central, 6) != 0) {
    if (haveCentral) esp_now_del_peer(central);
    memcpy(central, from, 6);
    espnowAddPeer(central);
    haveCentral = true;
    Serial.printf("Central found: %02x:%02x:%02x:%02x:%02x:%02x\n", central[0], central[1], central[2], central[3],
                  central[4], central[5]);
  }
  applyConfig(doc["cfg"].as<JsonObjectConst>());
}

void sendDoc(JsonDocument& doc) {
  handleBeacon();            // echo the newest beacon: the central only accepts recent ones
  if (!haveCentral) return;  // no valid beacon yet: the central would reject it anyway
  static uint8_t buf[MAX_MSG + 64 + LINK_OVERHEAD];
  size_t n = serializeJson(doc, (char*)buf, sizeof(buf) - LINK_OVERHEAD);
  n = linkSign(buf, n, centralBoot, centralCounter);
  esp_err_t err = esp_now_send(central, buf, n);
  if (err == ESP_ERR_ESPNOW_NO_MEM) {  // send queue full: wait and retry once
    delay(20);
    err = esp_now_send(central, buf, n);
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
                minRssi, haveCentral ? "sent to central" : "NOT sent, no valid beacon yet", (unsigned)txFail.load());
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
  Serial.printf("MAC %s, ESP-NOW channel %d, waiting for the central's beacon\n", WiFi.macAddress().c_str(),
                ESPNOW_CHANNEL);
}

void loop() {
  handleBeacon();  // apply new settings before the scan; sendDoc() checks again before sending
  scanAndSend();
  if (millis() - lastHeartbeat > HEARTBEAT_MS) {
    lastHeartbeat = millis();
    sendStatus();
  }
}
