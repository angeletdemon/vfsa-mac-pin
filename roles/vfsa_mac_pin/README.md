# vfsa_mac_pin

The role behind `playbooks/deploy-vfsa-mac-pin.yml`. The walkthrough is the
README at the top of this repository.

| File | Does |
|---|---|
| `files/vfsa-vf-mac-pin.sh` | Runs on the hypervisor: `check`, `pin-xml`, `pin-runtime`. Also usable by hand. |
| `tasks/read.yml` | Reads FortiOS and the hypervisor, matches the hypervisor to its HA node. Changes nothing. |
| `tasks/apply.yml` | Pins what `read.yml` found unpinned, then reads both ends again and asserts the result. |
| `defaults/main.yml` | Every variable, with its default. |
