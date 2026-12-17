// Blue-Handed ESP32 scanning node (final firmware).
//
// Flow (report 6.2.1 ESP32):
//   init passive BLE sniffer -> connect Wi-Fi -> connect MQTT ->
//   loop: scan for SCAN_SECONDS, keep devices with RSSI >= threshold,
//         publish one JSON batch {node, seq, devices[], beacons[]} to blue-handed/scan/<NODE_ID>.
//         Each device carries the MEDIAN RSSI of the window (not the mean: fades do not move it),
//         the sample count n and the maximum.
//
// Node beacon: every node also advertises a short non-connectable BLE beacon (manufacturer data
//   0xFFFF, "BH", node id) about every 1.5 s. Nodes report the beacons they hear in "beacons";
//   the server fits the path loss exponent n from these node-to-node distances. A beacon only counts
//   if it came from the node's own BLE address (sent in its heartbeat as "ble_mac"); anything else
//   claiming to be a beacon is treated as an ordinary device.
//
// The node also:
//   - publishes a retained heartbeat to blue-handed/status/<NODE_ID> every 10 s,
//     with an MQTT "last will" of {"status":"offline"} so the dashboard sees it drop,
//   - listens on blue-handed/config/all and blue-handed/config/<NODE_ID> for
//     {"min_rssi": -85, "scan_seconds": 3} and saves them in flash (NVS),
//   - forwards hints the server uses to recognise earphones: service UUIDs,
//     GAP appearance, manufacturer company id and first data byte.
//
// Build with the PlatformIO environment "node". Settings go in include/secrets.h.

#include <Arduino.h>
#include <ArduinoJson.h>
#include <BLEAdvertisedDevice.h>
#include <BLEDevice.h>
#include <BLEScan.h>
#include <Preferences.h>
#include <PubSubClient.h>
#include <WiFi.h>

#include <algorithm>
#include <map>
#include <string>
#include <vector>

#include "secrets.h"

#ifdef MQTT_USE_TLS
#include <WiFiClientSecure.h>
#endif

#ifndef NODE_ID
#define NODE_ID "node-1"
#endif
#ifndef MQTT_USER
#define MQTT_USER ""
#endif
#ifndef MQTT_PASSWORD
#define MQTT_PASSWORD ""
#endif
#ifndef TOPIC_PREFIX
#define TOPIC_PREFIX "blue-handed"
#endif

static const char* FW_VERSION = "1.1.0";
static const size_t MAX_DEVICES_PER_MSG = 20;   // keeps each MQTT message under the buffer size
static const size_t MQTT_BUFFER = 4096;
static const uint32_t HEARTBEAT_MS = 10000;
static const size_t MAX_TRACKED = 150;          // protects RAM in a crowded room
static const size_t MAX_SAMPLES = 40;           // RSSI samples kept per device per window (for the median)
static const size_t MAX_BEACONS = 12;
static const uint16_t BEACON_COMPANY = 0xFFFF;  // Bluetooth SIG "reserved for testing"
static const uint16_t BEACON_INTERVAL = 2400;   // units of 0.625 ms = 1.5 s: short and infrequent

// Runtime settings (changed from the dashboard over MQTT, stored in NVS).
static int minRssi = -90;
static int scanSeconds = 3;

static String topicScan, topicStatus, topicConfigAll, topicConfigMine;

#ifdef MQTT_USE_TLS
WiFiClientSecure net;
#else
WiFiClient net;
#endif
PubSubClient mqtt(net);
Preferences prefs;
BLEScan* scanner = nullptr;

// One entry per MAC seen during the current scan window.
struct Seen {
  std::vector<int8_t> samples;  // every RSSI heard in the window; the median is sent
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
struct Beacon {
  std::string mac;  // BLE address it was heard from: the server only trusts it if this is the node's own
  std::vector<int8_t> samples;
};
static std::map<std::string, Beacon> beaconSeen;  // node id -> beacon
static SemaphoreHandle_t seenLock;
static uint32_t seq = 0;
static uint32_t lastHeartbeat = 0;

// Median of a non-empty list (lower middle for an even count, in whole dBm).
static int median(std::vector<int8_t> v) {
  std::sort(v.begin(), v.end());
  return v[(v.size() - 1) / 2];
}

// ---------------------------------------------------------------- BLE callback
class ScanCallbacks : public BLEAdvertisedDeviceCallbacks {
  void onResult(BLEAdvertisedDevice dev) override {
    int rssi = dev.getRSSI();
    if (rssi < minRssi) return;  // "Ignore device (outside exam zone)"

    // Another node's beacon: remember its RSSI. Anyone can advertise this payload, so it is ALSO reported
    // as a normal device below; the server drops it from the device list only if the address is a node's own.
    if (dev.haveManufacturerData()) {
      auto md = dev.getManufacturerData();
      if (md.length() > 4 && (uint8_t)md[0] == (BEACON_COMPANY & 0xFF) && (uint8_t)md[1] == (BEACON_COMPANY >> 8) &&
          md[2] == 'B' && md[3] == 'H') {
        std::string id(md.c_str() + 4, md.length() - 4);
        xSemaphoreTake(seenLock, portMAX_DELAY);
        if (beaconSeen.size() < MAX_BEACONS || beaconSeen.count(id)) {
          auto& b = beaconSeen[id];
          b.mac = dev.getAddress().toString().c_str();
          if (b.samples.size() < MAX_SAMPLES) b.samples.push_back((int8_t)rssi);
        }
        xSemaphoreGive(seenLock);
      }
    }

    std::string mac = dev.getAddress().toString().c_str();
    xSemaphoreTake(seenLock, portMAX_DELAY);
    if (seen.size() >= MAX_TRACKED && seen.find(mac) == seen.end()) {
      xSemaphoreGive(seenLock);
      return;
    }
    Seen& s = seen[mac];
    if (s.samples.size() < MAX_SAMPLES) s.samples.push_back((int8_t)rssi);