"""PlatformIO pre-script. Always link and package each image from scratch."""

Import("env")  # noqa: F821 - provided by SCons
for command in ("CCCOM", "CXXCOM"):
    env[command] = "ccache " + env[command]  # noqa: F821
