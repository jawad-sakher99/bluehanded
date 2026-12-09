// Blue-Handed central: ESP-NOW <-> USB serial bridge (PlatformIO env "central").
//
// One central ESP32 is plugged into the Raspberry Pi with a USB cable.
//
//   nodes --ESP-NOW--> central --USB serial, one JSON line per valid packet--> Pi
//     {"rssi":-48,"from":"aa:bb:cc:dd:ee:ff","msg":{...the node's JSON...}}
//
//   Pi --USB serial, one JSON line--> central --ESP-NOW broadcast every 2 s--> nodes
//     {"min_rssi":-90,"scan_seconds":3}         {"cfg":{"min_rssi":-90,"scan_seconds":3}}
//
// The broadcast doubles as a beacon: nodes learn the central's MAC address from it,
// so no address has to be configured on any board.
//
// Every packet is signed with the team key (include/link_key.h, format in
// include/espnow_link.h). The central forwards only node packets with a valid tag that
// echo one of its last BEACON_WINDOW beacons, so forged and replayed packets never
// reach the Pi. It does not parse the node messages; the server does.

#include <Arduino.h>
#include <Preferences.h>

#include <atomic>

#include "espnow_link.h"

static const uint32_t BEACON_MS = 2000;
static const uint32_t BEACON_WINDOW = 5;  // node packets may echo a beacon up to ~10 s old
static const uint32_t REPORT_MS = 10000;
static const size_t RX_QUEUE_LEN = 16;
// shortcut: duplicates are caught only among the last RECENT tags; raise it if more than
// ~RECENT packets arrive per BEACON_WINDOW (about 6 nodes sending 4+ packets per scan).
static const size_t RECENT = 128;

struct Packet {
  uint8_t mac[6];
  int8_t rssi;
  uint16_t len;
  uint8_t data[ESP_NOW_MAX_DATA_LEN_V2];
};

static QueueHandle_t rxQueue;
static std::atomic<uint32_t> dropped{0};
static uint32_t badTag = 0, tooOld = 0, lastReport = 0;

static uint32_t bootId;            // power-up number, stored in flash, only goes up
static uint8_t recentTags[RECENT][LINK_TAG];  // replays inside the window carry the same tag
static size_t recentNext = 0;
static uint32_t beaconCounter = 0;

static char config[200] = "{}";  // last config line from the Pi, re-broadcast as beacon
static char lineBuf[sizeof(config)];
static size_t lineLen = 0;
static uint32_t lastBeacon = 0;

// Runs in the Wi-Fi task: copy and hand over, never block on Serial or hash here.
static void onRecv(const esp_now_recv_info_t* info, const uint8_t* data, int len) {
  if (len <= 0 || len > (int)ESP_NOW_MAX_DATA_LEN_V2) return;
  static Packet p;  // only the Wi-Fi task calls this, so one buffer is enough
  memcpy(p.mac, info->src_addr, 6);
  p.rssi = info->rx_ctrl ? info->rx_ctrl->rssi : 0;
  p.len = len;
  memcpy(p.data, data, len);
  if (xQueueSend(rxQueue, &p, 0) != pdTRUE) dropped++;
}

static void broadcastConfig() {
  // The "cfg" wrapper tells nodes this is the central's beacon, not another node's packet.
  uint8_t beacon[sizeof(config) + 16 + LINK_OVERHEAD];
  int n = snprintf((char*)beacon, sizeof(beacon) - LINK_OVERHEAD, "{\"cfg\":%s}", config);
  size_t len = linkSign(beacon, n, bootId, ++beaconCounter);
  esp_now_send(BROADCAST_ADDR, beacon, len);
  lastBeacon = millis();
}

static bool seenBefore(const uint8_t* tag) {
  for (auto& t : recentTags)
    if (memcmp(t, tag, LINK_TAG) == 0) return true;
  memcpy(recentTags[recentNext], tag, LINK_TAG);
  recentNext = (recentNext + 1) % RECENT;
  return false;
}

static void forward(Packet& p) {
  size_t len;
  uint32_t boot, counter;
  if (!linkVerify(p.mac, p.data, p.len, &len, &boot, &counter)) {
    badTag++;  // other key, other device, or forged
    return;
  }
  if (boot != bootId || beaconCounter - counter > BEACON_WINDOW || seenBefore(p.data + p.len - LINK_TAG)) {
    tooOld++;  // replayed, or echoes a beacon from before our last reset
    return;
  }
  if (len == 0 || p.data[0] != '{') return;
  // One packet must stay one line: control characters would split or corrupt it.
  for (size_t i = 0; i < len; i++)
    if (p.data[i] < 0x20) p.data[i] = ' ';
  Serial.printf("{\"rssi\":%d,\"from\":\"%02x:%02x:%02x:%02x:%02x:%02x\",\"msg\":", p.rssi, p.mac[0], p.mac[1],
                p.mac[2], p.mac[3], p.mac[4], p.mac[5]);
  Serial.write(p.data, len);
  Serial.print("}\n");
}

static void readConfigFromPi() {
  while (Serial.available()) {
    char c = Serial.read();
    if (c == '\n' || c == '\r') {
      lineBuf[lineLen] = 0;
      if (lineLen > 0 && lineBuf[0] == '{') {
        strcpy(config, lineBuf);
        broadcastConfig();  // tell the nodes now, not at the next beacon
      }
      lineLen = 0;
    } else if (lineLen < sizeof(lineBuf) - 1) {
      lineBuf[lineLen++] = c;
    }
  }
}

// Rejected packets are counted, not printed one by one: a wrong key on a node shows up here.
static void report() {
  uint32_t lost = dropped.exchange(0);
  if (lost || badTag || tooOld)
    Serial.printf("{\"central\":\"rejected\",\"bad_tag\":%u,\"too_old\":%u,\"queue_full\":%u}\n", (unsigned)badTag,
                  (unsigned)tooOld, (unsigned)lost);
  badTag = tooOld = 0;
  lastReport = millis();
}

void setup() {
  Serial.setRxBufferSize(1024);
  Serial.begin(115200);
  rxQueue = xQueueCreate(RX_QUEUE_LEN, sizeof(Packet));
  espnowBegin(onRecv);
  Preferences prefs;
  prefs.begin("central", false);
  bootId = prefs.getUInt("boot", 0) + 1;  // nodes trust beacons only from the highest number
  prefs.putUInt("boot", bootId);
  prefs.end();
  espnowAddPeer(BROADCAST_ADDR);
  uint32_t version = 0;
  esp_now_get_version(&version);
  // The server pushes the config when it sees this line (e.g. after the central resets).
  Serial.printf("\n{\"central\":\"ready\",\"mac\":\"%s\",\"channel\":%d,\"espnow_version\":%u,\"boot\":%u}\n",
                WiFi.macAddress().c_str(), ESPNOW_CHANNEL, (unsigned)version, (unsigned)bootId);
  broadcastConfig();
}

void loop() {
  static Packet p;
  while (xQueueReceive(rxQueue, &p, 0) == pdTRUE) forward(p);
  readConfigFromPi();
  if (millis() - lastBeacon >= BEACON_MS) broadcastConfig();
  if (millis() - lastReport >= REPORT_MS) report();
  delay(2);
}
