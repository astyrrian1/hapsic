// Stream the same timestamped inputs used by the Python safety contract.
#include <iostream>
#include <string>
#include "components/hapsic/duct_recovery.h"

int main() {
  esphome::hapsic::DuctRecovery guard;
  double t, rh, flow;
  int enabled, demand, firing;
  std::string report, ceiling;
  while (std::cin >> t >> rh >> flow >> report >> enabled >> demand >> ceiling >> firing) {
    guard.step(t, rh, flow, std::stod(report), enabled, demand, std::stod(ceiling), firing);
    std::cout << guard.name() << ' ' << guard.reason << ' ' << guard.cap << ' ' << guard.remaining << ' '
              << guard.record.reference << '\n';
  }
}
