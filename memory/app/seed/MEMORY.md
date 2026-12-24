---
id: MEMORY
title: Memory routing index
scope: index
status: active
version: 1
created_at: '{{now}}'
updated_at: '{{now}}'
source: seed
author_agent: human
---

# MEMORY.md — routing index

This file tells AI agents **which memory to load for which task**. Agents read it via `get_context`;
they cannot edit it directly (changes go through `propose_memory` → human approval).

Rules for agents:
1. Load `always` rows every time. Load `auto` rows only when the task matches their keywords.
2. Never load everything. If unsure, `search_memory` first.
3. New domain/project files route themselves via their own `keywords` front matter — no need to edit this table for each one.

## Routing

| memory | load | keywords | summary |
|---|---|---|---|
| global/rules | always | | How I want AI to work with me (long-term, human-approved) |
| global/profile | auto | profile, background, about me | Who I am, background, preferences |

## Layout

- `global/`   long-term facts and rules about me (protected, approval required)
- `domains/`  domain knowledge (e.g. `domains/cooking`, `domains/python`)
- `projects/` one file per project: current state on top, `## Progress log` appended below
- `events/YYYY/MM/` one file per session wrap-up (append-only history)
