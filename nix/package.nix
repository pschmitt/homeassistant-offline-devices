{
  lib,
  buildHomeAssistantComponent,
}:
let
  manifest = lib.importJSON ../custom_components/offline_devices/manifest.json;
in
buildHomeAssistantComponent {
  owner = "pschmitt";
  domain = "offline_devices";
  inherit (manifest) version;

  src = lib.fileset.toSource {
    root = ../.;
    fileset = ../custom_components;
  };

  meta = {
    description = "Home Assistant custom component: Offline Devices";
    homepage = "https://github.com/pschmitt/homeassistant-offline-devices";
    changelog = "https://github.com/pschmitt/homeassistant-offline-devices/releases";
    license = lib.licenses.gpl3Only;
    platforms = lib.platforms.linux;
  };
}
