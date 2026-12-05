#pragma once
// Shared by the scanner nodes (src/node.cpp) and the central (src/central.cpp).

#include <Arduino.h>
#include <WiFi.h>
#include <esp_now.h>

// All boards must use the same channel. Nothing joins a Wi-Fi network, so any
// 2.4 GHz channel works; pick a quiet one if channel 1 is crowded.
#define ESPNOW_CHANNEL 1

static const uint8_t BROADCAST_ADDR[6] = {0xff, 0xff, 0xff, 0xff, 0xff, 0xff};

// Wi-Fi radio on, no network joined, fixed channel, then ESP-NOW.
inline void espnowBegin(esp_now_recv_cb_t onRecv) {
  WiFi.mode(WIFI_STA);
  WiFi.setChannel(ESPNOW_CHANNEL);
  while (!WiFi.STA.started()) delay(50);
  if (esp_now_init() != ESP_OK) {
    Serial.println("ESP-NOW init failed, restarting");
    delay(1000);
    ESP.restart();
  }
  esp_now_register_recv_cb(onRecv);
}

inline void espnowAddPeer(const uint8_t* mac) {
  if (esp_now_is_peer_exist(mac)) return;
  esp_now_peer_info_t peer = {};
  memcpy(peer.peer_addr, mac, 6);
  peer.channel = ESPNOW_CHANNEL;
  peer.ifidx = WIFI_IF_STA;
  esp_now_add_peer(&peer);
}
