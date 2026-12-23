#!/bin/bash
set -e

echo "Validating ESPHome configuration..."
esphome config stamplc.yaml

echo "Compiling ESPHome firmware..."
if [[ -n "${CI:-}" || "${HAPSIC_PRESUBMIT_CLEAN:-0}" == "1" ]]; then
  esphome clean stamplc.yaml
else
  rm -f \
    .esphome/build/stamplc-hapsic/.pioenvs/*/firmware.bin \
    .esphome/build/stamplc-hapsic/.pioenvs/*/firmware.elf \
    .esphome/build/stamplc-hapsic/.pioenvs/*/firmware.factory.bin \
    .esphome/build/stamplc-hapsic/.pioenvs/*/firmware.ota.bin
fi
esphome compile stamplc.yaml

echo "Verification complete!"
