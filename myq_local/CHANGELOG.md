# Changelog

Full notes for each version are on the
[GitHub releases page](https://github.com/cbusillo/myq-local-hass-addons/releases).

## 0.4.2

- Brief hub reconnects no longer make the door unavailable. The hub ends its
  session every few hours and usually reconnects within a second. The cover
  now keeps its last confirmed state for up to 30 seconds while the hub
  reconnects. Motion commands are still refused until the new session reports.
- When a hub session ends with a protocol error, the log says which one.

## 0.4.1

- The **Close quietly** button now has a stable entity id, so a reinstall
  recreates the same id that automations use.

## 0.4.0

- Added a **Close quietly** button that closes without the opener's
  flash-and-beep warning. Use it only where someone can see the door. Do not
  expose it to HomeKit, voice assistants, or unattended automations.

## 0.3.0

- G0401 enrollment no longer requires knowing the door-sensor ID first. The
  app's web UI finds the paired sensors and guides you through confirming the
  door's.

## 0.2.0

- Added the MYQ-G0401-ES firmware 1.10 enrollment path and `myq-enroll
  profiles`. The 050DCTWF firmware 3.13 path remains as a community reference.

## 0.1.1

- First experimental release: local control of a stock myQ hub through your
  existing MQTT broker.
