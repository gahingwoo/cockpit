# SPDX-License-Identifier: LGPL-2.1-or-later
# supported OSes for beibooting; entries are os-release keys
# keep this in sync with bots/lib/testmap.py
supported_oses: 'list[dict[str, str | None]]' = [
    # rolling release
    {"ID": "arch", "VERSION_ID": None},

    # match/describe CentOS separately, it's the upstream of all RHEL clones
    {"ID": "centos", "PLATFORM_ID": "platform:el9"},
    {"ID": "centos", "PLATFORM_ID": "platform:el10"},
    {"PLATFORM_ID": "platform:el8"},
    {"PLATFORM_ID": "platform:el9"},
    {"PLATFORM_ID": "platform:el10"},

    {"ID": "debian", "VERSION_ID": "12"},
    {"ID": "debian", "VERSION_ID": "13"},
    # rolling release
    {"ID": "debian", "VERSION_ID": None},

    {"ID": "fedora", "VERSION_ID": "42"},
    {"ID": "fedora", "VERSION_ID": "43"},
    {"ID": "fedora", "VERSION_ID": "44"},
    {"ID": "fedora", "VERSION_ID": "45"},

    {"ID": "ubuntu", "VERSION_ID": "24.04"},
    {"ID": "ubuntu", "VERSION_ID": "25.10"},
    {"ID": "ubuntu", "VERSION_ID": "26.04"},

    # no /etc/os-release: the bridge and beiboot make one up from the macOS
    # version; see cockpit.bridge.darwin_os_release()
    {"ID": "macos", "VERSION_CODENAME": "ventura"},
    {"ID": "macos", "VERSION_CODENAME": "sonoma"},
    {"ID": "macos", "VERSION_CODENAME": "sequoia"},
    {"ID": "macos", "VERSION_CODENAME": "tahoe"},
]
