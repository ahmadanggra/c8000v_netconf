# Project: Demo configuring cisco c8000v using netconf

A demo to configure cisco c8000v ios-xe using netconf approach

## Goal
- Creating python script to configure host with data in `hosts.yml` with netconf approach
- The script should be using candidate datastore steps:
  Lock running > Lock Candidate > Edit Config Candidate > Commit Confirmed 5 Minutes > Commit Running > Unlock Candidate & Running

## Workflow/Rules
- Makesure python environment venv created in directory .venv
- Work only from virtual environment
- Install python requirements listed on requirements.txt
- Configure listed device in `hosts.yml`
- Verify the result using `show ip ospf neighbor` and `show ip route ospf` make sure route `192.168.1.1/32` installed
- Write rendered xlm configuration into rendered_config with configuration name like hostname_conf.xml. for example rendered_config/hostname_conf.xml
- Create README.md based on what written in script and write function relationship in README.md
- Ask engineer before running the script for script review
- If a request is ambiguous or has multiple reasonable interpretations, ask a clarifying question before writing code

## Reference
https://www.cisco.com/c/en/us/td/docs/ios-xml/ios/prog/configuration/1713/b_1713_programmability_cg/m_1713_prog_yang_netconf.html