// Stream the same timestamped inputs used by the Python safety contract.
#include <iostream>
#include <string>
#include "components/hapsic/duct_recovery.h"

int main() {
  esphome::hapsic::DuctRecovery guard;
  double t, rh, flow, ceiling;
  int enabled, demand, firing;
  std::string report;
  while (std::cin >> t >> rh >> flow >> report >> enabled >> demand >> ceiling >> firing) {
    guard.step(t, rh, flow, std::stod(report), enabled, demand, ceiling, firing);
    std::cout << guard.name() << ' ' << guard.reason << ' ' << guard.cap << ' ' << guard.remaining << ' '
              << guard.record.reference << '\n';
  }
}
