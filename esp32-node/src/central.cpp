// Blue-Handed central: ESP-NOW <-> USB serial bridge (PlatformIO env "central").
//
// One central ESP32 is plugged into the Raspberry Pi with a USB cable.
//
//   nodes --ESP-NOW--> central --USB serial, one JSON line per packet--> Pi
//     {"rssi":-48,"from":"aa:bb:cc:dd:ee:ff","msg":{...the node's JSON...}}
//
//   Pi --USB serial, one JSON line--> central --ESP-NOW broadcast every 2 s--> nodes
//     {"min_rssi":-90,"scan_seconds":3}         {"cfg":{"min_rssi":-90,"scan_seconds":3}}
//
// The broadcast doubles as a beacon: nodes learn the central's MAC address from it,
// so nothing has to be configured on any board. The central does not parse the
// node messages; the server does.

#include <Arduino.h>

#include <atomic>

#include "espnow_link.h"

static const uint32_t BEACON_MS = 2000;
static const size_t RX_QUEUE_LEN = 16;

struct Packet {
  uint8_t mac[6];
  int8_t rssi;
  uint16_t len;
  char data[ESP_NOW_MAX_DATA_LEN_V2];
};

static QueueHandle_t rxQueue;
static std::atomic<uint32_t> dropped{0};

static char config[200] = "{}";  // last config line from the Pi, re-broadcast as beacon
static char lineBuf[sizeof(config)];
static size_t lineLen = 0;
static uint32_t lastBeacon = 0;

// Runs in the Wi-Fi task: copy and hand over, never block on Serial here.
static void onRecv(const esp_now_recv_info_t* info, const uint8_t* data, int len) {
  if (len <= 0 || len > (int)ESP_NOW_MAX_DATA_LEN_V2 || data[0] != '{') return;
  static Packet p;  // only the Wi-Fi task calls this, so one buffer is enough
  memcpy(p.mac, info->src_addr, 6);
  p.rssi = info->rx_ctrl ? info->rx_ctrl->rssi : 0;
  p.len = len;
  memcpy(p.data, data, len);
  if (xQueueSend(rxQueue, &p, 0) != pdTRUE) dropped++;
}

static void broadcastConfig() {
  // The "cfg" wrapper tells nodes this is the central's beacon, not another node's broadcast.
  char beacon[sizeof(config) + 16];
  int n = snprintf(beacon, sizeof(beacon), "{\"cfg\":%s}", config);
  esp_now_send(BROADCAST_ADDR, (const uint8_t*)beacon, n);
  lastBeacon = millis();
}

static void forward(Packet& p) {
  // One packet must stay one line: control characters would split or corrupt it.
  for (uint16_t i = 0; i < p.len; i++)
    if ((uint8_t)p.data[i] < 0x20) p.data[i] = ' ';
  Serial.printf("{\"rssi\":%d,\"from\":\"%02x:%02x:%02x:%02x:%02x:%02x\",\"msg\":", p.rssi, p.mac[0], p.mac[1],
                p.mac[2], p.mac[3], p.mac[4], p.mac[5]);
  Serial.write((const uint8_t*)p.data, p.len);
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

void setup() {
  Serial.setRxBufferSize(1024);
  Serial.begin(115200);
  rxQueue = xQueueCreate(RX_QUEUE_LEN, sizeof(Packet));
  espnowBegin(onRecv);
  espnowAddPeer(BROADCAST_ADDR);
  uint32_t version = 0;
  esp_now_get_version(&version);
  // The server pushes the config when it sees this line (e.g. after the central resets).
  Serial.printf("\n{\"central\":\"ready\",\"mac\":\"%s\",\"channel\":%d,\"espnow_version\":%u}\n",
                WiFi.macAddress().c_str(), ESPNOW_CHANNEL, (unsigned)version);
}

void loop() {
  static Packet p;
  while (xQueueReceive(rxQueue, &p, 0) == pdTRUE) forward(p);
  readConfigFromPi();
  if (millis() - lastBeacon >= BEACON_MS) broadcastConfig();
  if (uint32_t n = dropped.exchange(0)) Serial.printf("{\"central\":\"overflow\",\"dropped\":%u}\n", (unsigned)n);
  delay(2);
}
