#include "components/hapsic_diagnostics/forecast.h"

#include <array>
#include <iostream>

int main() {
  using namespace esphome::hapsic_diagnostics;
  std::string line;
  while (std::getline(std::cin, line)) {
    std::istringstream input(line);
    std::array<double, 13> a;
    for (double &v : a) {
      std::string field;
      if (!(input >> field))
        return 1;
      v = std::stod(field);
    }
    std::cout << forecast_json({a[0], a[1], a[2], a[3], a[4], a[5], a[6], a[7], a[8], a[9], a[10], a[11], a[12]})
              << '\n';
  }
}
