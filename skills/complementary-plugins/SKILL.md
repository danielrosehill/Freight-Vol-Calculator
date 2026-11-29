---
name: complementary-plugins
description: List and install plugins that complement freight-vol-calculator: procurement-tools. Use on "what goes with this plugin", "related plugins".
---

# Complementary plugins

Plugins that split a job with `freight-vol-calculator` or hand work to and from it.

| Plugin | Marketplace | What it adds | Repo |
|--------|-------------|--------------|------|
| `procurement-tools` | `danielrosehill` | Product research and procurement skills with a particular focus on technical specification conformance — does this part actually meet the… | https://github.com/danielrosehill/procurement-tools-plugin |

## Procedure

1. Show the table above. Mark any plugin already installed (`claude plugins list`).
2. For each one the user wants, install it:
   ```bash
   claude plugins marketplace add danielrosehill/Claude-Code-Plugins   # once per machine
   claude plugins install procurement-tools@danielrosehill
   ```
3. If the user's setup discovers skills on demand instead of installing plugins (a skills catalogue or
   gateway), say so and don't install: search the catalogue for the plugin name instead.

## How they fit

- procurement-tools picks the part and supplier, freight-vol-calculator works out pallets, containers and freight per unit.
