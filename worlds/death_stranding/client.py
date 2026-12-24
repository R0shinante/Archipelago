"""Archipelago client for Death Stranding (PC).

  * network (CommonClient) : connection, checks, received items, victory;
  * memory (memory.py)     : resources, stocks, likes, order counters, and the title of the latest checkpoint
                             (detection of completed main orders);
  * titles (savewatch)     : reading a checkpoint title (completed or not, order number);
  * manual mode            : /check <location> sends a check by hand.

Player commands: /ds_status, /ds_items, /ds_held, /ds_likes, /ds_orders, /ds_standard, /ds_bot (+ their _rebase), /ds_stock, /ds_stock_mode, /ds_stock_pool,
/ds_stock_target, /ds_titles.
Test and diagnostic commands (off until /ds_debug on): /ds_give, /ds_effect, /ds_likes_give, /ds_stock_give, /ds_kill, /ds_hp, /ds_items_reset,
/ds_counters, /ds_memdiff, /ds_memdump.
"""
from __future__ import annotations

import asyncio
import random
import time
import json
import os
import re
import typing

import Utils
from CommonClient import CommonContext, ClientCommandProcessor, get_base_parser, gui_enabled, logger, server_loop
from MultiServer import mark_raw
from NetUtils import ClientStatus

from .data import BASE_ID, EPISODES, ORDER_TO_LOCATION, implied_completed
from .locations import BOT_ORDER_BASE_ID, ORDER_PROGRESS_BASE_ID, STANDARD_ORDER_BASE_ID, location_name_to_id
from .memory import GameMemory, PymemBackend, format_word, hexdump_lines, memdiff
from .savewatch import DEFAULT_COMPLETED_WORDS

# lieu -> episode (option episode_gating) : meme table que la generation (data.EPISODES) ; le prologue (episode 0) n'est jamais retenu
EPISODE_OF_LOCATION: typing.Dict[int, int] = {location_name_to_id[name]: ep for ep, names in EPISODES.items() if ep > 0 for name in names}

# Familles de checks par type de commande lues dans la table de compteurs nommes : (base d'id, prefixe d'option, libelle, nom du lieu)
ORDER_TYPES = {"bot": (BOT_ORDER_BASE_ID, "bot", "bot orders", "Bot Orders")}

MAP_FILE = "memory_map.json"
PROGRESS_FILE = "DeathStranding_progress.json"
SETTINGS_FILE = "DeathStranding_settings.json"
SAVE_POLL_SECONDS = 2.0


def load_map() -> dict:
    import pkgutil
    default = json.loads(pkgutil.get_data(__name__, "memory_map.default.json").decode("utf-8"))
    path = Utils.user_path(MAP_FILE)
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            logger.info(f"Memory configuration: {path}")
            user = json.load(f)
        missing = [k for k in default if k not in user and not k.startswith("_")]
        if missing:   # un fichier d'une ancienne version ne doit pas masquer les sections ajoutees depuis
            logger.info(f"Memory configuration: sections missing from your file, using the package values: {', '.join(missing)}")
            user = {**{k: default[k] for k in missing}, **user}
        return user
    logger.info("Memory configuration: package defaults.")
    return default


RESEND_SECONDS = 15.0


def plan_location_sends(wanted: typing.Iterable[int], checked: typing.Set[int], server_locations: typing.Set[int],
                        sent_at: typing.Dict[int, float], now: float, resend: float = RESEND_SECONDS
                        ) -> typing.Tuple[typing.List[int], typing.List[int]]:
    """Decide quoi envoyer au serveur. Renvoie (a_envoyer, inconnus_du_serveur).

    - un lieu deja coche cote serveur n'est jamais renvoye ;
    - un lieu envoye est renvoye au plus toutes les `resend` secondes tant que le serveur ne l'a pas confirme ;
    - un lieu que le serveur ne connait pas (partie generee avec une autre version de l'APWorld) n'est jamais envoye.
    """
    pending = set(wanted) - checked
    unknown = sorted(pending - server_locations) if server_locations else []
    pending -= set(unknown)
    to_send = sorted(c for c in pending if now - sent_at.get(c, -1e9) >= resend)
    return to_send, unknown


def _json_load(name: str) -> dict:
    try:
        with open(Utils.user_path(name), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _json_save(name: str, data: dict) -> None:
    try:
        with open(Utils.user_path(name), "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1)
    except OSError:
        logger.warning(f"Cannot write {name}.")


class DeathStrandingCommandProcessor(ClientCommandProcessor):
    def _debug_enabled(self) -> bool:
        """Test and diagnostic commands (the ones that WRITE to the game, and the read-only research tools) are off by default:
        /ds_debug on enables them for the current session (never saved: they are off at every client start)."""
        if getattr(self.ctx, "debug_commands", False):
            return True
        self.output("Debug command disabled. Type /ds_debug on to enable it (until the client is closed).")
        return False

    def _cmd_ds_debug(self, mode: str = "") -> None:
        """Enables or disables the test and diagnostic commands: /ds_debug on | off (disabled at every client start)."""
        m = mode.strip().lower()
        if m in ("on", "off"):
            self.ctx.debug_commands = (m == "on")
        names = "/ds_give, /ds_effect, /ds_likes_give, /ds_stock_give, /ds_kill, /ds_hp, /ds_items_reset, /ds_counters, /ds_memdiff, /ds_memdump"
        self.output(f"Debug commands {'ENABLED' if getattr(self.ctx, 'debug_commands', False) else 'disabled'}: {names}. "
                    "Usage: /ds_debug on | off.")

    @mark_raw
    def _cmd_check(self, name: str = "") -> None:
        """Sends a check by hand: /check <exact location name>"""
        loc = name.strip()
        if loc not in location_name_to_id:
            self.output(f"Unknown location: {loc}")
            return
        self.ctx.manual_checks.add(location_name_to_id[loc])
        self.output(f"Check queued: {loc}")

    def _cmd_locations(self) -> None:
        """Lists the remaining locations."""
        for name, code in location_name_to_id.items():
            if code in self.ctx.missing_locations:
                self.output(name)

    def _cmd_ds_status(self) -> None:
        """Does the client see the game and the inventory?"""
        ctx = self.ctx
        if not ctx.backend.attached() and not ctx.backend.attach():
            self.output("Game not found (ds.exe). Start the game and load a save.")
            return
        obj = ctx.memory.resolve_object()
        if obj is None:
            self.output("Game detected, but inventory not found (main menu? save not loaded?).")
            return
        self.output(f"Inventory found at {obj:#x}.")
        for name in ctx.map.get("inventory", {}).get("resources", {}):
            self.output(f"  {name} : {ctx.memory.read_resource(name)} (quantity, maximum)")

    def _cmd_ds_give(self, *args: str) -> None:
        """[debug] /ds_give <resource> <quantity>   e.g. /ds_give Chiral Crystals 100"""
        if not self._debug_enabled():
            return
        if len(args) < 2:
            self.output("Usage: /ds_give <resource> <quantity>")
            return
        resource = " ".join(args[:-1])
        try:
            n = int(args[-1])
        except ValueError:
            self.output("Invalid quantity.")
            return
        new = self.ctx.memory.add_resource(resource, n)
        self.output(f"{resource} -> {new}" if new is not None else "Failed (see /ds_status).")

    @mark_raw
    def _cmd_ds_effect(self, name: str = "") -> None:
        """[debug] Tests a trap or an effect: /ds_effect <name>  (e.g. /ds_effect Injury, /ds_effect Blood Bag). Without a name: list."""
        if not self._debug_enabled():
            return
        ctx = self.ctx
        traps = {k: v for d in ("traps", "boosts") for k, v in ctx.map.get(d, {}).items() if not k.startswith("_")}
        all_names = list(traps) + [k for k, v in ctx.map.get("item_grants", {}).items()
                                   if k.endswith("Trap")]
        q = name.strip().lower()
        match = [n for n in all_names if q and q in n.lower()]
        if len(match) != 1:
            self.output("Traps and effects: " + ", ".join(all_names) + ("  -> give the name." if q else ""))
            return
        n = match[0]
        if n in traps:
            status, done = apply_effects(ctx.memory, traps[n])
            self.output({"ok": f"{n} : " + ", ".join(f"{f} {r[0]:.1f} -> {r[1]:.1f}" for f, r in done),
                         "wait": "Player unreadable (menu? loading?). See /ds_hp.",
                         "fail": "Inconsistent value: effect dropped."}[status])
        else:
            g = ctx.map["item_grants"][n]
            q2 = ctx.memory.add_resource(g["resource"], int(g["amount"]))
            self.output(f"{n} : {g['resource']} -> {q2}" if q2 is not None else "Inventory unreadable (see /ds_status).")

    def _cmd_ds_held(self) -> None:
        """Checks held back, waiting for an "Episode N Access" item (episode_gating option)."""
        ctx = self.ctx
        if not ctx.slot_data.get("episode_gating"):
            self.output("The episode_gating option is not enabled in this game: no check is held back.")
            return
        if not ctx.held_codes:
            self.output("No check held back.")
            return
        for code in sorted(ctx.held_codes):
            self.output(f"  {ctx.location_names.lookup_in_game(code)} (episode {EPISODE_OF_LOCATION[code]})")

    def _cmd_ds_likes(self) -> None:
        """Likes read from memory (NPC / other players / total)."""
        v = self.ctx.memory.read_likes()
        if v is None:
            self.output("Likes unreadable (game not loaded?).")
            return
        self.output(f"Likes: NPC {v[0]} + players {v[1]} = {v[0] + v[1]}")
        st, step = self.ctx.likes_state, int(self.ctx.slot_data.get("likes_step", 0))
        if "baseline" in st and step:
            gained = max(0, v[0] + v[1] - int(st["baseline"]) - int(st.get("granted", 0)))
            self.output(f"Milestones: {gained} likes gained since the baseline ({st['baseline']}), next milestone at {(gained // step + 1) * step} "
                        f"(milestones reached: {len(self.ctx.likes_checks)}/{self.ctx.slot_data.get('likes_checks', 0)})")

    def _cmd_ds_orders(self) -> None:
        """Order-step counter read from memory and state of the order-progress milestones."""
        v = self.ctx.memory.read_order_progress()
        if v is None:
            self.output("Order counter unreadable (game not loaded?).")
            return
        self.output(f"Order-step counter: {v}")
        st, step = self.ctx.order_state, int(self.ctx.slot_data.get("order_step", 0))
        if "baseline" in st and step > 0:
            gained = max(0, v - int(st["baseline"]))
            self.output(f"Milestones: {gained} steps since the baseline ({st['baseline']}), next milestone at {(gained // step + 1) * step} "
                        f"(milestones reached: {len(self.ctx.order_checks)}/{self.ctx.slot_data.get('order_checks', 0)})")

    def _cmd_ds_orders_rebase(self) -> None:
        """Resets the order-progress milestone baseline to the current counter (checks already sent stay sent)."""
        v = self.ctx.memory.read_order_progress()
        if v is None:
            self.output("Order counter unreadable (game not loaded?).")
            return
        self.ctx.order_state["baseline"] = v
        self.ctx.save_progress()
        self.output(f"Order-progress baseline: {v}.")

    def _cmd_ds_standard(self) -> None:
        """Standard orders delivered (the game's exact counter) and state of the "Standard Orders" milestones."""
        v = self.ctx.memory.read_standard_orders()
        if v is None:
            self.output("Standard-order counter unreadable (game not loaded?).")
            return
        self.output(f"Standard orders delivered: {v}")
        st, step = self.ctx.standard_state, int(self.ctx.slot_data.get("standard_step", 0))
        if "baseline" in st and step > 0:
            gained = max(0, v - int(st["baseline"]))
            self.output(f"Milestones: {gained} delivery(ies) since the baseline ({st['baseline']}), next milestone at {(gained // step + 1) * step} "
                        f"(milestones reached: {len(self.ctx.standard_checks)}/{self.ctx.slot_data.get('standard_checks', 0)})")

    def _cmd_ds_standard_rebase(self) -> None:
        """Resets the standard-order milestone baseline to the current counter (checks already sent stay sent)."""
        v = self.ctx.memory.read_standard_orders()
        if v is None:
            self.output("Standard-order counter unreadable (game not loaded?).")
            return
        self.ctx.standard_state["baseline"] = v
        self.ctx.save_progress()
        self.output(f"Standard-order baseline: {v}.")

    def _explain_types_failure(self) -> None:
        named, why = self.ctx.memory.named_counters_report()
        if named is None:
            self.output(f"Order counters unreadable: {why}")
        elif self.ctx.memory.read_standard_orders() is None:
            self.output("Order counters unreadable: the standard-order counter (statistics table) is unreadable.")
        else:
            self.output("Order counters unreadable (game not loaded?).")

    def _type_status(self, kind: str) -> None:
        label, opt = ORDER_TYPES[kind][2], ORDER_TYPES[kind][1]
        t = self.ctx.memory.read_order_types()
        if t is None:
            self._explain_types_failure()
            return
        if kind == "bot" and not bot_orders_unlocked(self.ctx.save_checks, self.ctx.checked_locations, self.ctx.manual_checks):
            self.output(f"Deliveries of {label}: locked until Order {BOT_UNLOCK_ORDER} is completed (no bot order exists before that).")
            return
        if t[kind] is None:
            self.output(f"Deliveries of {label}: unavailable for now (the \"total\" counter does not exist yet on this save; the game creates it later).")
            return
        self.output(f"Deliveries of {label} (relative counter, up to a constant): {t[kind]}  [{self.ctx.memory.named_counters_report()[1]}]")
        st, step = self.ctx.type_state.get(kind, {}), int(self.ctx.slot_data.get(f"{opt}_step", 0))
        if "baseline" in st and step > 0:
            gained = max(0, t[kind] - int(st["baseline"]))
            self.output(f"Milestones: {gained} delivery(ies) since the baseline ({st['baseline']}), next milestone at {(gained // step + 1) * step} "
                        f"(milestones reached: {len(self.ctx.type_checks[kind])}/{self.ctx.slot_data.get(f'{opt}_checks', 0)})")

    def _type_rebase(self, kind: str) -> None:
        t = self.ctx.memory.read_order_types()
        if t is None:
            self._explain_types_failure()
            return
        if kind == "bot" and not bot_orders_unlocked(self.ctx.save_checks, self.ctx.checked_locations, self.ctx.manual_checks):
            self.output(f"Bot orders are locked until Order {BOT_UNLOCK_ORDER} is completed: no baseline to set yet.")
            return
        if t[kind] is None:
            self.output(f"Baseline of {ORDER_TYPES[kind][2]} not set: the \"total\" counter does not exist yet on this save (the game creates it later).")
            return
        self.ctx.type_state.setdefault(kind, {})["baseline"] = t[kind]
        self.ctx.save_progress()
        self.output(f"Baseline of {ORDER_TYPES[kind][2]}: {t[kind]}.")

    def _cmd_ds_bot(self) -> None:
        """Bot orders delivered (live counter) and state of the "Bot Orders" milestones."""
        self._type_status("bot")

    def _cmd_ds_bot_rebase(self) -> None:
        """Resets the bot-order milestone baseline to the current counter (checks already sent stay sent)."""
        self._type_rebase("bot")

    def _cmd_ds_counters(self, action: str = "", mode: str = "") -> None:
        """[debug, read-only] All the game's named counters. /ds_counters snap = snapshot; /ds_counters diff = what changed since the snapshot; /ds_counters save [name] = full file (DeathStranding_counters[_name].json); /ds_counters watch [on|off] = prints every change continuously; scan = restart the table search; partial = describe a rejected candidate table."""
        if not self._debug_enabled():
            return
        ctx = self.ctx
        if action.strip().lower() == "scan":
            ctx.table_scan_request = True
            self.output("Table search requested: it starts on the next cycle (a few seconds); the result is shown in the console. Wait until the save is fully loaded (in game, no loading screen).")
            return
        if action.strip().lower() == "partial":
            cand = ctx.memory.dump_candidate()
            if not cand:
                self.output("No candidate table: run /ds_counters scan first (the search must have seen the \"nobot\" signature without accepting the table).")
                return
            names = {bytes.fromhex(c["key"]).hex(): n for n, c in ctx.map.get("named_counters", {}).get("counters", {}).items()}
            old = ctx.partial_snap
            ctx.partial_snap = cand
            path = Utils.user_path("DeathStranding_counters_partial.json")
            try:
                with open(path, "w", encoding="utf-8") as f:
                    json.dump({"time": time.strftime("%Y-%m-%d %H:%M:%S"), "base": hex(ctx.memory.scan_candidate[0]), "slots": ctx.memory.scan_candidate[1],
                               "known": names, "counters": cand}, f, indent=1, sort_keys=True)
                where = f" File: {path}"
            except OSError as e:
                where = f" (cannot write: {e})"
            self.output(f"Rejected candidate table: {len(cand)} counters, including " + ", ".join(f"{n}={cand[k]}" for k, n in names.items() if k in cand) + "." + where)
            if old is not None:
                diff = [f"  {k} : {old.get(k, 'absent')} -> {v}" + (f"   [{names[k]}]" if k in names else "") for k, v in sorted(cand.items()) if old.get(k) != v]
                self.output(f"{len(diff)} counter(s) differ from the previous /ds_counters partial:" if diff else "No change since the previous /ds_counters partial (frozen table or nothing happened in between).")
                for line in diff[:25]:
                    self.output(line)
            else:
                self.output("Make a delivery in game, wait for the save (~1 min), then run /ds_counters partial again: we will see whether this table moves (live) or is a stale copy.")
            return
        dump = ctx.memory.dump_named_table()
        if dump is None:
            self._explain_types_failure()
            return
        known = {bytes.fromhex(c["key"]).hex(): n for n, c in ctx.map.get("named_counters", {}).get("counters", {}).items()}
        act = (action.strip() + " " + mode.strip()).strip().lower()
        if act == "snap":
            ctx.counters_snap = dump
            self.output(f"Snapshot taken: {len(dump)} counters. Do the action to test in game, wait for the save to finish (about a minute), then /ds_counters diff.")
        elif act == "diff":
            if ctx.counters_snap is None:
                self.output("No snapshot: run /ds_counters snap first.")
                return
            old = ctx.counters_snap
            lines = [f"  {k} : {old[k] if k in old else 'absent'} -> {v}" + (f"   [{known[k]}]" if k in known else "")
                     for k, v in sorted(dump.items()) if old.get(k) != v]
            lines += [f"  {k} : {old[k]} -> gone" + (f"   [{known[k]}]" if k in known else "") for k in sorted(old) if k not in dump]
            self.output(f"{len(lines)} counter(s) differ from the snapshot ({len(old)} -> {len(dump)} counters):" if lines else "No counter changed since the snapshot.")
            for line in lines[:40]:
                self.output(line)
            if len(lines) > 40:
                self.output(f"  ... and {len(lines) - 40} more (use /ds_counters save).")
        elif act in ("watch", "watch on", "watch off"):
            ctx.counters_watch = act != "watch off" and not (act == "watch" and ctx.counters_watch)
            ctx.counters_watch_last = None
            self.output("Watch mode ON: every named-counter change is printed to the console (every 5 s). Remember to turn it off after the test: /ds_counters watch off."
                        if ctx.counters_watch else "Watch mode off.")
        elif act == "save" or act.startswith("save "):
            tag = "".join(c for c in act[5:] if c.isalnum() or c in "-_")[:24]       # /ds_counters save n36 -> DeathStranding_counters_n36.json (compare plusieurs sauvegardes sans ecraser)
            path = Utils.user_path(f"DeathStranding_counters_{tag}.json" if tag else "DeathStranding_counters.json")
            try:
                with open(path, "w", encoding="utf-8") as f:
                    json.dump({"time": time.strftime("%Y-%m-%d %H:%M:%S"), "known": known, "counters": dump}, f, indent=1, sort_keys=True)
                self.output(f"{len(dump)} counters written to {path}")
            except OSError as e:
                self.output(f"Cannot write: {e}")
        else:
            self.output(f"{len(dump)} counters in the named table ({len(known)} used by the client). /ds_counters snap | diff | save [name] | watch [on|off] | scan | partial")

    def _cmd_ds_likes_rebase(self) -> None:
        """Resets the likes milestone baseline to the current total (checks already sent stay sent)."""
        v = self.ctx.memory.read_likes()
        if v is None:
            self.output("Likes unreadable (game not loaded?).")
            return
        self.ctx.likes_state.update(baseline=v[0] + v[1], granted=0)
        self.ctx.save_progress()
        self.output(f"Likes milestone baseline: {v[0] + v[1]}.")

    def _cmd_ds_likes_give(self, which: str = "", amount: str = "") -> None:
        """[debug] /ds_likes_give <npc|players> <quantity>"""
        if not self._debug_enabled():
            return
        try:
            n = int(amount)
        except ValueError:
            n = None
        if which not in ("npc", "players") or n is None:
            self.output("Usage: /ds_likes_give <npc|players> <quantity>")
            return
        r = self.ctx.memory.add_likes(which, n)
        self.output(f"Likes {which} -> {r}" if r is not None else "Likes unreadable (game not loaded?).")

    def _cmd_ds_memdiff(self, action: str = "", zone: str = "inventory", size: str = "") -> None:
        """[debug, read-only] Snapshot then comparison of a game memory zone. /ds_memdiff snap [inventory|player|all|@0xOFFSET] [hex size] = snapshot;
        /ds_memdiff diff = words changed since the snapshot; /ds_memdiff ptrs = nearby zones. Writes nothing to the game."""
        if not self._debug_enabled():
            return
        ctx = self.ctx
        action, zone = action.strip().lower(), (zone or "inventory").strip().lower()
        if not ctx.backend.attached() and not ctx.backend.attach():
            self.output("Game not found (ds.exe).")
            return
        try:
            n = int(size, 16) if size else None
        except ValueError:
            n = None
        if action == "ptrs":
            ptrs = ctx.memory.parent_pointers()
            if not ptrs:
                self.output("Parent object not found (game not loaded?).")
                return
            inv = ctx.memory.resolve_object()
            self.output(f"{len(ptrs)} nearby branch(es) (offset -> address); use /ds_memdiff snap @0x<offset> [hex size]:")
            for off, p in ptrs:
                tag = "  <- inventory" if p == inv else ("  <- player" if p == ctx.memory._player_object() else "")
                self.output(f"  @{off:#06x} -> {p:#x}{tag}")
            return
        if action == "snap" and zone == "all":
            zones = {z: ctx.memory.read_zone(z, n or 0x4000) for z in ctx.memory.heap_zones()}
            zones = {z: d for z, d in zones.items() if d is not None}
            if not zones:
                self.output("No readable zone (game not loaded?).")
                return
            ctx.memdiff_snap = ("all", zones)
            self.output(f"Snapshot of {len(zones)} nearby zones ({', '.join(zones)}) of {n or 0x4000:#x} bytes each. Do the action to test, then /ds_memdiff diff.")
            return
        if action == "diff" and getattr(ctx, "memdiff_snap", None) and ctx.memdiff_snap[0] == "all":
            total = 0
            for z, old in ctx.memdiff_snap[1].items():
                new = ctx.memory.read_zone(z, len(old))
                changes = memdiff(old, new) if new is not None else []
                if not changes:
                    continue
                tag = {"@0x54c8": " (inventory)", "@0x54e0": " (player)"}.get(z, "")
                self.output(f"Zone {z}{tag}: {len(changes)} word(s) changed out of {len(old) // 4}.")
                for off, a, b in changes[:25]:
                    self.output(f"  {z}+{off:#06x} : {format_word(a)} -> {format_word(b)}")
                if len(changes) > 25:
                    self.output(f"  ... and {len(changes) - 25} more")
                total += len(changes)
            if not total:
                self.output("No word changed in any zone.")
            return
        if action == "snap":
            data = ctx.memory.read_zone(zone, n)
            if data is None:
                self.output("Zone not found (zones: inventory, player, @0x<offset>; game not loaded?).")
                return
            ctx.memdiff_snap = (zone, data)
            self.output(f"Snapshot of zone \"{zone}\": {len(data):#x} bytes. Do the action to test, then /ds_memdiff diff.")
        elif action == "diff":
            if not getattr(ctx, "memdiff_snap", None):
                self.output("No snapshot: run /ds_memdiff snap first.")
                return
            zone, old = ctx.memdiff_snap
            new = ctx.memory.read_zone(zone, len(old))
            if new is None:
                self.output("Zone unreadable (game not loaded?).")
                return
            changes = memdiff(old, new)
            self.output(f"Zone \"{zone}\": {len(changes)} word(s) changed out of {len(old) // 4}.")
            for off, a, b in changes[:80]:
                self.output(f"  +{off:#06x} : {format_word(a)} -> {format_word(b)}")
            if len(changes) > 80:
                self.output(f"  ... and {len(changes) - 80} more (take a snapshot closer to the action).")
        else:
            self.output("Usage: /ds_memdiff snap [inventory|player|all|@0xOFFSET] [hex size]  then  /ds_memdiff diff  (/ds_memdiff ptrs: lists nearby branches)")

    def _cmd_ds_memdump(self, zone: str = "inventory", offset: str = "0", length: str = "400") -> None:
        """[debug, read-only] Prints bytes of a zone (4-byte words in hexadecimal). /ds_memdump inventory 3800 400 = 0x400 bytes from +0x3800."""
        if not self._debug_enabled():
            return
        ctx = self.ctx
        if not ctx.backend.attached() and not ctx.backend.attach():
            self.output("Game not found (ds.exe).")
            return
        try:
            off, n = int(offset, 16), min(int(length, 16), 0x1000)
        except ValueError:
            self.output("Usage: /ds_memdump [inventory|player|@0xOFFSET] <hex offset> <hex length, max 1000>")
            return
        data = ctx.memory.read_zone(zone or "inventory", off + n)
        if data is None:
            self.output("Zone not found (game not loaded?).")
            return
        self.output(f"Zone \"{zone}\" +{off:#x}, {n:#x} bytes:")
        for line in hexdump_lines(data[off:off + n], off):
            self.output(line)

    def _cmd_ds_hp(self) -> None:
        """[debug] Reads the player's health from memory (test before enabling DeathLink)."""
        if not self._debug_enabled():
            return
        ctx = self.ctx
        if not ctx.backend.attached() and not ctx.backend.attach():
            self.output("Game not found (ds.exe).")
            return
        v = ctx.memory.read_vitals()
        self.output(f"Health: {v[0]:.0f} / {v[1]:.0f}" if v else "Health not found (menu? loading? save not loaded?).")

    def _cmd_ds_kill(self) -> None:
        """[debug] Sets Sam's health to 0 (checks that it really kills him)."""
        if not self._debug_enabled():
            return
        ok = self.ctx.memory.kill_player()
        self.output("Health set to 0." if ok else "Impossible (game not loaded or inconsistent values). See /ds_hp.")

    def _cmd_ds_items(self) -> None:
        """Items received from the server and items already applied in game."""
        ctx = self.ctx
        names = [ctx.item_names.lookup_in_game(i.item) for i in ctx.items_received]
        self.output(f"Items received: {len(names)}; applied: {ctx.applied_index} (key {ctx._progress_key()})")
        for k, n in enumerate(names[-5:], start=max(0, len(names) - 5)):
            self.output(f"  #{k} {n} {'(applied)' if k < ctx.applied_index else '(PENDING)'}")
        if ctx.applied_index > len(names):
            self.output("Applied index is higher than the number of items received: /ds_items_reset to realign it.")

    def _cmd_ds_items_reset(self, n: str = "") -> None:
        """[debug] Realigns the applied-items index: /ds_items_reset <n>  (items from n on will be applied again)"""
        if not self._debug_enabled():
            return
        try:
            idx = int(n)
        except ValueError:
            self.output("Usage: /ds_items_reset <n>  (0 = apply everything again; beware of resources already added)")
            return
        self.ctx.applied_index = max(0, idx)
        self.ctx.save_progress()
        self.output(f"Applied index: {self.ctx.applied_index}")

    @mark_raw
    def _cmd_ds_stock(self, facility: str = "") -> None:
        """Material stocks of a facility: /ds_stock [facility]  (default: the one(s) receiving items)"""
        ctx = self.ctx
        if not ctx.backend.attached() and not ctx.backend.attach():
            self.output("Game not found (ds.exe). Start the game and load a save.")
            return
        known = ctx.map.get("facilities", {}).get("stock", {})
        names = [facility.strip()] if facility.strip() else ctx.stock_targets()
        if ctx.memory.stock_base() is None:
            self.output("Stocks not found (main menu? save not loaded? offsets to check).")
            return
        for n in names:
            if n not in known:
                self.output(f"Unknown facility: {n}. Examples: {', '.join(list(known)[:4])}...")
                continue
            vals = {m: ctx.memory.read_stock(n, m) for m in known[n]}
            self.output(f"{n} : " + ", ".join(f"{m} {v}" for m, v in vals.items()))

    def _cmd_ds_stock_mode(self, mode: str = "") -> None:
        """Where received materials go: /ds_stock_mode random (random facility) or target (chosen facility)"""
        if mode not in ("random", "target"):
            cur = self.ctx.settings.get("stock_mode") or self.ctx.map.get("facilities", {}).get("stock_mode", "random")
            self.output(f"Current mode: {cur}. Usage: /ds_stock_mode random | target")
            return
        self.ctx.settings["stock_mode"] = mode
        _json_save(SETTINGS_FILE, self.ctx.settings)
        self.output(f"Material distribution mode: {mode}")

    @mark_raw
    def _cmd_ds_stock_pool(self, names: str = "") -> None:
        """Limits random mode to some facilities: /ds_stock_pool Name1; Name2; Name3   (/ds_stock_pool all to take them all again)"""
        known = self.ctx.map.get("facilities", {}).get("stock", {})
        n = names.strip()
        if n.lower() in ("", "all", "tout"):
            self.ctx.settings.pop("stock_pool", None)
            _json_save(SETTINGS_FILE, self.ctx.settings)
            self.output(f"Pool: all facilities ({len(known)}).")
            return
        wanted = [x.strip() for x in n.split(";") if x.strip()]
        bad = [x for x in wanted if x not in known]
        if bad:
            self.output(f"Unknown facilities: {', '.join(bad)}")
            return
        self.ctx.settings["stock_pool"] = wanted
        _json_save(SETTINGS_FILE, self.ctx.settings)
        self.output(f"Random mode pool: {', '.join(wanted)}")

    @mark_raw
    def _cmd_ds_stock_target(self, facility: str = "") -> None:
        """Chooses the facility that receives materials: /ds_stock_target <facility>  (e.g. Port Knot City)"""
        n = facility.strip()
        if n not in self.ctx.map.get("facilities", {}).get("stock", {}):
            self.output(f"Unknown facility: {n!r}. See /ds_stock for an example name.")
            return
        self.ctx.settings["stock_target"] = [n]
        _json_save(SETTINGS_FILE, self.ctx.settings)
        self.output(f"Received materials will be credited to: {n}")

    def _cmd_ds_stock_give(self, *args: str) -> None:
        """[debug] /ds_stock_give <material> <quantity>   e.g. /ds_stock_give Metals 50  (credits the chosen facility)"""
        if not self._debug_enabled():
            return
        if len(args) < 2:
            self.output("Usage: /ds_stock_give <Resins|Metals|Ceramics|Chemicals|Special Alloys|Chiral Crystals> <quantity>")
            return
        try:
            n = int(args[-1])
        except ValueError:
            self.output("Invalid quantity.")
            return
        material = " ".join(args[:-1])
        for f in self.ctx.stock_targets():
            new = self.ctx.memory.add_stock(f, material, n)
            self.output(f"{f} / {material} -> {new}" if new is not None else f"Failed for {f} (see /ds_stock).")

    # -- titres de points de controle ------------------------------------
    def _cmd_ds_titles(self) -> None:
        """Language diagnostic: reads ALL checkpoint titles from memory (~1 min) and says whether each is recognised as an order completed."""
        ctx = self.ctx
        if not ctx.backend.attached():
            self.output("The game is not attached.")
            return
        words = ctx.completed_words
        self.output("Searching memory for checkpoint titles (about 1 minute)...")

        async def run() -> None:
            loop = asyncio.get_running_loop()
            try:
                titles = await loop.run_in_executor(None, ctx.memory.list_titles, ctx.title_zones or None)
                if not titles:
                    titles = await loop.run_in_executor(None, ctx.memory.list_titles, None)
            except Exception as e:      # noqa: BLE001 - diagnostic : on affiche l'erreur
                self.output(f"Read failed: {e}")
                return
            if not titles:
                self.output("No title of the form \"<state>: No. N \"name\" - hh:mm:ss\" found. Save in game (accept or complete an order) and try again, "
                            "and send a screenshot of the title shown in the load menu if nothing appears.")
                return
            from .memory import _fold, state_completed
            for state, num, name, hhmmss in sorted(titles, key=lambda t: t[3])[-12:]:
                ok = state_completed(_fold(state), words)
                self.output(f"  state \"{state}\" | no. {num} \"{name}\" | {hhmmss} -> {'COMPLETED' if ok else 'not completed'}")
            self.output("If a completed order is marked \"not completed\", add a fragment of the state word (no accents, lowercase) to saves.completed_words in memory_map.json, or report it.")

        asyncio.ensure_future(run())


class DeathStrandingContext(CommonContext):
    game = "Death Stranding"
    command_processor = DeathStrandingCommandProcessor
    items_handling = 0b111

    def __init__(self, server_address, password):
        super().__init__(server_address, password)
        self.manual_checks: set[int] = set()
        self.save_checks: set[int] = set()
        self.sent_at: dict[int, float] = {}
        self.warned_unknown: set[int] = set()
        self.applied_index = 0
        self.likes_checks: set[int] = set()
        self.likes_state: dict = {}
        self.likes_history: typing.List[int] = []
        self.order_checks: set[int] = set()
        self.order_state: dict = {}
        self.order_history: typing.List[int] = []
        self.standard_checks: set[int] = set()
        self.standard_state: dict = {}
        self.standard_history: typing.List[int] = []
        self.type_checks: typing.Dict[str, set] = {"bot": set()}
        self.type_state: typing.Dict[str, dict] = {}
        self.type_history: typing.List[tuple] = []
        self.title_zones: typing.Optional[typing.List[typing.Tuple[int, int]]] = None
        self.title_seen: typing.Set[typing.Tuple[int, str]] = set()
        self.partial_snap: typing.Optional[typing.Dict[str, int]] = None        # /ds_counters partial : dernier contenu de la table candidate
        self.table_scan_request = False                    # /ds_counters scan : relance la recherche de la table tout de suite
        self.title_seen_all: typing.Set[typing.Tuple[int, str]] = set()      # tous les titres vus, quel que soit l'etat (deduction des commandes precedentes)
        self.title_baselined = False
        self.title_force_full = False
        self.title_hint_failed = False
        self.types_source_logged = False
        self.repair_last: typing.Optional[tuple] = None
        self.repair_marks: tuple = (None, None)
        self.debug_commands = False      # commandes de test qui ecrivent dans le jeu : coupees a chaque lancement (/ds_debug on)
        self.bot_hold_state: dict = {}
        self.bot_hold_logged = False
        self.sig_times: typing.List[float] = []       # heures des fins de commande principale / speciale reconnues dans les compteurs, pas encore identifiees
        self.sig_last_ta = None
        self.created_keys: typing.Dict[str, float] = {}      # cle -> heure de creation (120 s), pour les cles marqueurs de commande
        self.marker_done: typing.Set[tuple] = set()
        self.flag_orders_done: typing.Set[int] = set()       # commandes deja enregistrees par leur drapeau (EARLY_ORDER_FLAGS)
        self.bot_hold_keys: typing.Optional[typing.Set[str]] = None     # cles de la table au releve precedent (detecte les creations)
        self.raw_logged: typing.Optional[tuple] = None
        self.bot_was_missing = False          # « total » absent de la table (debut de partie) : bot indisponible, base du bot differee a son apparition
        self.bot_rebase_pending = True        # base du bot a recaler sur la sauvegarde actuellement chargee (lancement du client, retour a une sauvegarde plus ancienne)
        self.bot_last_total: typing.Optional[int] = None
        self.bot_lock_logged = False
        self.title_burst_until = 0.0
        self.title_active_logged = False
        self.title_last_main: typing.Optional[typing.Tuple[int, int]] = None
        self.title_none_logged = False
        self.title_full_end = -1e9         # fin (horloge de la boucle) de la derniere recherche complete
        self.title_empty_streak = 0        # recherches completes vides de suite : espace les prochaines
        self.title_alert_until = 0.0       # jusqu'ici : cadence soutenue apres une variation des compteurs de livraisons
        self.unlisted_seen: typing.Set[int] = set()
        self.counters_snap: typing.Optional[typing.Dict[str, int]] = None
        self.counters_watch: bool = False
        self.held_codes: typing.Set[int] = set()
        self.held_logged: typing.Set[int] = set()
        self.counters_watch_last: typing.Optional[typing.Dict[str, int]] = None
        self.memdiff_snap: typing.Optional[typing.Tuple[str, typing.Any]] = None     # photo de /ds_memdiff snap (zone, octets)
        self.slot_data: dict = {}
        self.finished = False
        self.map = load_map()
        self.settings = _json_load(SETTINGS_FILE)
        self.backend = PymemBackend(self.map.get("process_name", "ds.exe"))
        self.memory = GameMemory(self.map, self.backend)
        self._warned_item: typing.Optional[int] = None
        self.death_pending = False
        self.alive_polls = 0
        self.death_suppress_until = 0.0
        # mots du fichier de configuration : ils s'AJOUTENT aux mots par defaut
        self.completed_words = tuple(dict.fromkeys((*DEFAULT_COMPLETED_WORDS, *self.map.get("saves", {}).get("completed_words", ()))))

    def hint_windows(self) -> typing.Optional[typing.List[typing.Tuple[int, int]]]:
        """Zone de la memoire ou le jeu a place ses donnees lors de la derniere session (memorisee) : la recherche y commence."""
        h = self.settings.get("mem_hint")
        if isinstance(h, list) and len(h) == 2 and 0 < int(h[0]) < int(h[1]):
            return [(int(h[0]), int(h[1]) - int(h[0]))]
        return None

    def update_hint(self, addresses: typing.Iterable[int], margin: int = 768 << 20) -> None:
        addresses = list(addresses)
        if not addresses:
            return
        new = [max(0, min(addresses) - margin), max(addresses) + margin]
        old = self.settings.get("mem_hint")
        if not (isinstance(old, list) and len(old) == 2 and abs(int(old[0]) - new[0]) < (128 << 20) and abs(int(old[1]) - new[1]) < (128 << 20)):
            self.settings["mem_hint"] = new
            _json_save(SETTINGS_FILE, self.settings)

    def register_completed_orders(self, numbers: typing.Iterable[int], source: str = "save") -> None:
        newly: typing.List[int] = []
        for n in numbers:
            loc = ORDER_TO_LOCATION.get(n)
            if loc is None:
                # les commandes standard / optionnelles ont des numeros a partir de 100 environ ; en dessous, il peut s'agir d'une commande
                # principale absente de la liste (voir « Limites connues ») : on le signale une fois pour aider a completer la liste
                if n < 100 and n not in self.unlisted_seen:
                    self.unlisted_seen.add(n)
                    logger.info(f"Order no. {n} completed, but it is not in the list of checks (missing main order?). "
                                f"Please report it with its name and episode.")
                else:
                    logger.debug(f"Order no. {n} completed (not in the list of checks: ignored).")
                continue
            code = location_name_to_id[loc]
            if code not in self.save_checks:
                self.save_checks.add(code)
                logger.info(f"Order completed ({source}): {loc}" if source != "inference" else
                            f"Order completed (inferred: a save title of a later order proves it): {loc}")
                newly.append(n)
        if newly:
            self.sig_times, orphans = unmatched_signatures(self.sig_times, time.time(), len(newly), source in ("counter", "marker"))
            if orphans:
                top = max(newly)
                maybe = sorted((n for n in ORDER_TO_LOCATION if n < top and location_name_to_id[ORDER_TO_LOCATION[n]] not in self.save_checks
                                and location_name_to_id[ORDER_TO_LOCATION[n]] not in self.checked_locations), reverse=True)[:orphans]
                logger.warning(f"{orphans} main or special order end(s) spotted in the counters could not be identified: the game only keeps the "
                               f"last completed order at each save. " + (f"Probably: {' ; '.join(ORDER_TO_LOCATION[n] for n in maybe)}. " if maybe else "")
                               + "If its check was not sent, send it with /check <exact location name> (e.g. /check "
                               + (ORDER_TO_LOCATION[maybe[0]] if maybe else "Order 63 - Network Activation Key Delivery: Edge Knot City") + ").")

    def infer_from_titles(self, seen_all: typing.Iterable[typing.Tuple[int, str]]) -> None:
        """NEW titles (any state): prove that the "Story: Yes" orders of earlier episodes (and of strictly sequential chains) are completed."""
        known = {c - BASE_ID for c in (self.save_checks | self.checked_locations) if 0 < c - BASE_ID < 1000}
        implied: typing.Set[int] = set()
        for n, _ in sorted(set(seen_all)):
            got = implied_completed(n, known | implied)
            if got:
                logger.debug(f"Title of order no. {n} seen: inferring orders {got}.")
            implied |= set(got)
        self.register_completed_orders(sorted(implied), "inference")

    def stock_targets(self) -> typing.List[str]:
        """Installations qui recoivent les materiaux : reglage utilisateur, sinon valeur par defaut du paquet."""
        t = self.settings.get("stock_target") or self.map.get("facilities", {}).get("stock_target") or []
        return [t] if isinstance(t, str) else list(t)

    def stock_targets_for(self, index: int) -> typing.List[str]:
        """Installation(s) creditee(s) pour l'objet n°`index` : au hasard dans le pool (reproductible), ou la cible choisie."""
        fac = self.map.get("facilities", {})
        stock = fac.get("stock", {})
        if (self.settings.get("stock_mode") or fac.get("stock_mode", "random")) == "random":
            pool = self.settings.get("stock_pool") or fac.get("stock_pool") or list(stock)
            valid = sorted(p for p in pool if p in stock) or sorted(stock)
            return [random.Random(f"{self._progress_key()}:{index}").choice(valid)]
        return self.stock_targets()

    def _progress_key(self) -> str:
        # Archipelago 0.6 : `seed_name` reste None cote client, la vraie graine est dans `server_seed_name`.
        return f"{self.server_seed_name or self.seed_name}:{self.team}:{self.slot}"

    async def server_auth(self, password_requested: bool = False):
        if password_requested and not self.password:
            await super().server_auth(password_requested)
        await self.get_username()
        await self.send_connect()

    def on_package(self, cmd: str, args: dict):
        if cmd == "Connected":
            self.slot_data = args.get("slot_data", {})
            self.sent_at.clear()
            self.applied_index = _json_load(PROGRESS_FILE).get(self._progress_key(), 0)
            self.likes_state = _json_load(PROGRESS_FILE).get(self._progress_key() + ":likes") or {}
            self.likes_checks.clear()
            self.order_state = _json_load(PROGRESS_FILE).get(self._progress_key() + ":orders") or {}
            self.order_checks.clear()
            self.standard_state = _json_load(PROGRESS_FILE).get(self._progress_key() + ":standard") or {}
            self.standard_checks.clear()
            self.type_state = {k: (_json_load(PROGRESS_FILE).get(self._progress_key() + ":" + k) or {}) for k in ORDER_TYPES}
            self.type_checks = {k: set() for k in ORDER_TYPES}
            # checks retenus (option episode_gating) : ils ne sont pas rejoues par la detection, on les retrouve ici
            self.save_checks |= set(_json_load(PROGRESS_FILE).get(self._progress_key() + ":held") or [])
            if self.slot_data.get("death_link"):
                Utils.async_start(self.update_death_link(True))

    def on_deathlink(self, data: dict):
        super().on_deathlink(data)
        if self.slot_data.get("death_link"):
            self.death_pending = True

    def run_gui(self):
        from kvui import GameManager

        class DSManager(GameManager):
            logging_pairs = [("Client", "Archipelago")]
            base_title = "Archipelago Death Stranding Client"

        self.ui = DSManager(self)
        self.ui_task = asyncio.create_task(self.ui.async_run(), name="UI")

    def save_progress(self) -> None:
        data = _json_load(PROGRESS_FILE)
        data[self._progress_key()] = self.applied_index
        if self.likes_state:
            data[self._progress_key() + ":likes"] = self.likes_state
        if self.order_state:
            data[self._progress_key() + ":orders"] = self.order_state
        if self.standard_state:
            data[self._progress_key() + ":standard"] = self.standard_state
        for k, st in self.type_state.items():
            if st:
                data[self._progress_key() + ":" + k] = st
        data[self._progress_key() + ":held"] = sorted(self.held_codes)
        _json_save(PROGRESS_FILE, data)


def likes_baseline_ready(history: typing.List[int], in_game: bool, needed: int = 3) -> bool:
    """La base n'est fixee que si Sam est en jeu (vie lisible) et que le total est identique sur `needed` lectures
    consecutives : pendant un chargement, les compteurs valent brievement 0."""
    return in_game and len(history) >= needed and len(set(history[-needed:])) == 1


def likes_milestones(total: int, baseline: int, granted: int, step: int, count: int) -> typing.List[int]:
    """Codes des paliers de likes atteints. Gain = total - baseline - likes accordes par des objets AP (jamais negatif)."""
    from .locations import LIKES_BASE_ID
    if step <= 0 or count <= 0:
        return []
    gained = max(0, total - baseline - granted)
    return [LIKES_BASE_ID + n for n in range(1, count + 1) if n * step <= gained]


def order_progress_milestones(current: int, baseline: int, step: int, count: int) -> typing.List[int]:
    """Codes des paliers de progression des commandes atteints (gain = compteur - base, jamais negatif)."""
    from .locations import ORDER_PROGRESS_BASE_ID
    if step <= 0 or count <= 0:
        return []
    gained = max(0, current - baseline)
    return [ORDER_PROGRESS_BASE_ID + n for n in range(1, count + 1) if n * step <= gained]


def standard_progress_milestones(current: int, baseline: int, step: int, count: int) -> typing.List[int]:
    """Codes des paliers « Standard Orders » atteints (gain = compteur - base, jamais negatif)."""
    from .locations import STANDARD_ORDER_BASE_ID
    if step <= 0 or count <= 0:
        return []
    gained = max(0, current - baseline)
    return [STANDARD_ORDER_BASE_ID + n for n in range(1, count + 1) if n * step <= gained]


def order_type_milestones(base_id: int, current: int, baseline: int, step: int, count: int) -> typing.List[int]:
    """Codes des paliers atteints pour un type de commande (gain = compteur - base, jamais negatif)."""
    if step <= 0 or count <= 0:
        return []
    gained = max(0, current - baseline)
    return [base_id + n for n in range(1, count + 1) if n * step <= gained]


REPAIR_WINDOW = 300.0      # secondes : delai maximal entre la hausse du total et l'apparition de la cle « repair » (releves en jeu : 36 a 124 s, selon les dialogues)


def victory_ready(last: int, manual_checks: typing.Set[int], save_checks: typing.Set[int], held_codes: typing.Set[int]) -> bool:
    """Victoire : la derniere commande de l'objectif a ete terminee DANS LA PARTIE (detection) ou cochee a la main, et son check n'est pas retenu.
    Les lieux deja coches cote serveur (collect / release d'un autre joueur) ne comptent pas : ils ne prouvent pas que la commande est faite."""
    return last in manual_checks or last in (save_checks - held_codes)


BOT_UNLOCK_ORDER = 24      # aucune commande de bot n'existe dans le jeu avant la fin de la commande n°24


def bot_orders_unlocked(save_checks: typing.Set[int], checked_locations: typing.Set[int], manual_checks: typing.Set[int]) -> bool:
    """Les commandes de bot ne peuvent exister qu'apres la commande n°24 : jusqu'ici, ni base ni palier de bot (evite une base posee trop tot).
    La commande est reconnue par la detection, par le serveur (deja envoyee) ou cochee a la main."""
    code = location_name_to_id.get(ORDER_TO_LOCATION.get(BOT_UNLOCK_ORDER, ""))
    return code is None or code in save_checks or code in checked_locations or code in manual_checks


def episodes_needed(ep: int, mode: str = "sequential") -> typing.List[int]:
    """Objets « Episode N Access » exigés pour un lieu de l'épisode `ep` : tous les précédents (sequential) ou le sien seul (independent)."""
    return [ep] if mode == "independent" else list(range(1, ep + 1))


def episodes_held(codes: typing.Iterable[int], received_episodes: typing.Set[int],
                  episode_of: typing.Optional[typing.Dict[int, int]] = None, mode: str = "sequential") -> typing.Set[int]:
    """Option « retenir les checks selon les acces d'episode » : parmi `codes`, ceux qu'il faut garder en attente.
    Meme regle que la logique de generation (create_regions) : un lieu de l'episode N (N >= 1) demande les objets Episode 1 a N Access.
    `received_episodes` = numeros des objets « Episode N Access » deja recus (objets de depart compris). Un lieu hors des episodes
    (likes, progression, commandes standard, bot, prologue) n'est jamais retenu."""
    episode_of = EPISODE_OF_LOCATION if episode_of is None else episode_of
    held = set()
    for code in codes:
        ep = episode_of.get(code)
        if ep and any(e not in received_episodes for e in episodes_needed(ep, mode)):
            held.add(code)
    return held


def counters_changes(old: typing.Optional[typing.Dict[str, int]], new: typing.Dict[str, int]) -> typing.List[typing.Tuple[str, typing.Optional[int], typing.Optional[int]]]:
    """Differences entre deux photos de la table nommee : [(cle, ancienne valeur ou None si absente, nouvelle valeur ou None si disparue)], triees par cle.
    Sert au mode de recherche `/ds_counters watch` (lecture seule) ; sans photo precedente, rien n'est signale."""
    if old is None:
        return []
    out = [(k, old.get(k), v) for k, v in new.items() if old.get(k) != v]
    out += [(k, v, None) for k, v in old.items() if k not in new]
    return sorted(out)


def repair_progress(prev: typing.Optional[typing.Tuple[int, int, int]], cur: typing.Tuple[int, int, int], now: float,
                    marks: typing.Tuple[typing.Optional[float], typing.Optional[float]]) -> typing.Tuple[bool, typing.Tuple[typing.Optional[float], typing.Optional[float]]]:
    """Reconnait la commande de reparation n°62 dans la table de compteurs, d'un releve (nobot, total, repair) au suivant.
    Elle fait monter le total (sans toucher a « nobot ») et fait apparaitre la cle « repair » (0 -> 1) mais les deux n'arrivent pas ensemble : le jeu
    ecrit ses compteurs separement, la cle avec une quarantaine de secondes de retard (ou parfois avant). On note donc l'heure de chaque hausse et on conclut
    quand les deux ont eu lieu a moins de REPAIR_WINDOW secondes l'une de l'autre. `marks` = (heure de la hausse du total, heure de la hausse de repair) ;
    renvoie (reconnue, nouvelles marques). Tout autre ecart (commande ordinaire : « nobot » bouge ; autre sauvegarde chargee : repair saute) est ignore.
    Le titre du point de controle peut etre masque par une autre commande suivie (un bot, par exemple) ; ces compteurs, eux, ne mentent pas."""
    t_total, t_rep = marks
    if prev is not None and cur[0] == prev[0]:
        if cur[1] > prev[1]:
            t_total = now
        if cur[2] == prev[2] + 1:
            t_rep = now
    if t_total is not None and t_rep is not None and now - t_total <= REPAIR_WINDOW and now - t_rep <= REPAIR_WINDOW:
        return True, (None, None)
    return False, (t_total, t_rep)


# Rythme des recherches COMPLETES de titres en memoire (une recherche complete lit tout le tas du jeu : ~55 s). Avant, sans titre trouve (fin du jeu,
# sauvegarde sans point de controle recent), une nouvelle recherche partait 60 s apres le DEBUT de la precedente, soit ~90 % du temps a lire la memoire.
# Maintenant : l'attente se compte depuis la FIN de la derniere recherche et double a chaque recherche vide (60, 120, 240, 480, puis 600 s), SAUF pendant
# TITLE_ALERT_SECONDS apres une variation d'un compteur de livraisons (cadence d'avant). Releve en jeu 19/11 : le titre d'une commande principale n'apparait
# qu'au premier enregistrement du jeu, 148 a 225 s apres la hausse des compteurs (64, 65, 67) ; une alerte plus courte retarderait la detection.
TITLE_ALERT_SECONDS = 360.0
TITLE_IDLE_BASE = 60.0
TITLE_IDLE_MAX = 600.0
TITLE_RESCAN_SECONDS = 240.0


def title_idle_wait(empty_streak: int) -> float:
    """Attente (apres la fin de la derniere recherche complete) avant d'en refaire une, quand les `empty_streak` dernieres n'ont rien trouve."""
    return min(TITLE_IDLE_MAX, TITLE_IDLE_BASE * 2 ** max(0, empty_streak - 1))


def title_scan_due(now: float, zones: typing.Optional[list], last_start: float, last_end: float, empty_streak: int, force: bool, burst_until: float,
                   alert_until: float = 0.0) -> bool:
    """Faut-il lancer une recherche COMPLETE de titres maintenant ? (`zones` : None = jamais fait, [] = rien trouve, sinon zones surveillees.)"""
    if zones is None or force or now < burst_until:
        return True
    if not zones:
        if now < alert_until:                  # peu apres une livraison : le titre peut arriver d'une minute a l'autre, on relit en continu comme avant
            return now - last_start >= TITLE_IDLE_BASE          # exactement le rythme d'avant (60 s apres le DEBUT de la precedente)
        return now - last_end >= title_idle_wait(empty_streak)
    return now - last_start >= TITLE_RESCAN_SECONDS


# Retenue de la confirmation « livraison de bot » : le total monte avant « nobot » pendant la fin d'une commande ordinaire (cinematique, ecran de resultat,
# dialogues) et reste en avance de 20 a 100 s selon le rythme du joueur, parfois plus que les 90 s exigees pour croire a un bot. Deux signes (releves en jeu,
# 18/11) permettent de savoir que ce n'est PAS un bot, et on retient alors la confirmation (jamais de check perdu : on retarde seulement) :
#  - cle de likes cumules +1000 ou plus au meme moment que la hausse du total : commande speciale (62 : +1000 ; 70 : +101 000) ; la retenue dure jusqu'a
#    l'apparition de la cle « repair » (62) ou BOT_HOLD_SECONDS ;
#  - cle 4c615b8a... a 1 : livraison d'une commande standard en cours (0 -> 1 a la cinematique, 1 -> 0 a la sortie de l'ecran de resultat).
BOT_HOLD_SECONDS = 300.0
BOT_HOLD_LIKES_JUMP = 1000
BOT_HOLD_COINCIDENCE = 10.0          # ecart maximal (s) entre la hausse du total et le saut de likes (ou la creation d'une cle)
BOT_HOLD_MAX_NEW_KEYS = 12           # au-dela, c'est un chargement de sauvegarde (des dizaines de cles apparaissent d'un coup), pas une fin de commande
LIKES_STAT_KEY = "26adb4dfac794d7dbc80aa23969c7652"
DELIVERY_FLAG_KEY = "4c615b8a055c41ad89d8490292abbae7"


def bot_hold_step(state: dict, now: float, total: typing.Optional[int], repair: typing.Optional[int], likes: typing.Optional[int],
                  flag: typing.Optional[int], new_keys: int = 0, bot: typing.Optional[int] = None) -> bool:
    """Met a jour `state` (dict conserve d'un releve au suivant) avec un releve (total, repair, likes cumules, drapeau de livraison, nombre de cles creees depuis
    le releve precedent hors drapeau de livraison, valeur brute du compteur de bot) et renvoie True si la confirmation d'une livraison de bot doit etre retenue.
    Les valeurs None (illisibles) sont ignorees.
    Une hausse du total accompagnee (a 10 s pres) d'un saut de likes OU de la creation d'une cle est une fin de commande principale / speciale : elle est
    retenue BOT_HOLD_SECONDS et enregistree comme « candidate » pour `bot_absorb` (releve en jeu 19/11 : 62, 63, 64, 65, 67, 68 creent une cle avec le total ;
    4 bots et 2 marchandises perdues non)."""
    if total is not None and state.get("total") is not None and total > state["total"]:
        state["total_at"] = now
        state["bot_pre"] = state.get("bot")                    # valeur du bot juste avant cette hausse
    if likes is not None and state.get("likes") is not None and likes - state["likes"] >= BOT_HOLD_LIKES_JUMP:
        state["likes_at"] = now
    if 0 < new_keys <= BOT_HOLD_MAX_NEW_KEYS:
        state["key_at"] = now
    if repair is not None and state.get("repair") is not None and repair > state["repair"]:
        state["until"] = 0.0                                   # la 62 est terminee : le compteur de bot est revenu a sa valeur
        state["cand"] = None
    ta = state.get("total_at")
    for tag in ("likes_at", "key_at"):
        other = state.get(tag)
        if ta is not None and other is not None and abs(ta - other) <= BOT_HOLD_COINCIDENCE and state.get("paired_" + tag) != (ta, other):
            state["paired_" + tag] = (ta, other)
            state["until"] = max(state.get("until", 0.0), max(ta, other) + BOT_HOLD_SECONDS)
            if state.get("cand_ta") != ta and state.get("bot_pre") is not None:       # une seule candidate par hausse du total
                state["cand_ta"] = ta
                cand = state.get("cand") or {"pre": state["bot_pre"], "n": 0}
                cand["n"] += 1
                state["cand"] = cand
    for k, v in (("total", total), ("repair", repair), ("likes", likes), ("bot", bot)):
        if v is not None:
            state[k] = v
    if flag == 1:
        if state.get("flag_since") is None:
            state["flag_since"] = now
    elif flag is not None:
        state["flag_since"] = None
    flag_on = state.get("flag_since") is not None and now - state["flag_since"] <= BOT_HOLD_SECONDS
    return now < state.get("until", 0.0) or flag_on


def bot_absorb(state: dict, now: float, held: bool, flag: typing.Optional[int], bot: int, baseline: int) -> int:
    """Nombre de hausses du compteur de bot a ecarter (decalage de la base) : fin de retenue (delai ecoule) d'une ou plusieurs hausses « candidates » (fins de
    commande principale / speciale, voir `bot_hold_step`) restees sans compensation (`nobot` ou `repair` ne les a pas annulees) et visibles comme un gain.
    Rien tant qu'une livraison standard est en cours (drapeau a 1 : `nobot` va suivre) ; 0 si le gain est nul (un creux du compteur absorbe deja la hausse)."""
    cand = state.get("cand")
    if not cand or held or flag == 1:
        return 0
    state["cand"] = None
    excess, gain = bot - cand["pre"], bot - baseline
    return max(0, min(cand["n"], excess, gain))


# Marqueurs de fin de commande principale : cles de la table creees (absent -> 0 ou 1) dans le meme releve que la hausse du total (a 10 s pres) a la fin de CHAQUE
# commande. Identiques sur deux courses completes (19/11, 15:58 et 17:12, meme jeu) pour 63, 64, 65, 67, 68 ; 61 / 62 / 70 : releves des 18-19/11 (62 : 3 fois).
ORDER_MARKER_KEYS: typing.Dict[int, typing.Tuple[str, ...]] = {
    61: ("4374086b9e9b3ee88b4d803290017d75",),
    62: ("f496b86a3afa3f29ad6f18bc97c8045c",),
    63: ("d9574e651dcd36ed87180a9f278628e0",),
    64: ("4e96248a5d2e34fb8a57b7e6db2ad2ab",),
    65: ("d4a6a0e4aca4367b99d3d3e22ab040ed",),
    67: ("6f1785696af642fe8a24ca61bf9cc800",),
    68: ("6134f3c4104f33cf8afbd18145c9972e", "811181711eb83dfeab21291cc2e20b14", "d32463f383fa38a095d99a3f4b127210"),
    70: ("88a3ea04c3823061bcaebc35392411aa", "cd8735b9fac33b97a60a4025de0f97d3"),
}


def marker_orders(created: typing.Dict[str, float], total_at: typing.Optional[float], window: float = 10.0,
                  markers: typing.Optional[typing.Dict[int, typing.Tuple[str, ...]]] = None) -> typing.Set[int]:
    """Commandes principales dont TOUTES les cles marqueurs ont ete creees (`created` : cle -> heure) a `window` s ou moins de la derniere hausse du total."""
    if total_at is None:
        return set()
    markers = ORDER_MARKER_KEYS if markers is None else markers
    return {n for n, keys in markers.items() if keys and all(k in created and abs(created[k] - total_at) <= window for k in keys)}


# Drapeaux de fin des premieres commandes : cle creee (absent -> 0) par le jeu quand la commande est livree, puis PRESENTE tant que la sauvegarde existe (releve
# 21/11, partie neuve : creee 2 a 10 s apres le debut de la livraison, a chaque fois seule ou presque dans le releve ; on la retrouve, a 0, dans les tables des trois
# autres sauvegardes). Contrairement aux marqueurs ci-dessus, aucune hausse du total n'est necessaire (« total » n'existe pas en debut de partie) : la PRESENCE de la cle
# suffit, donc aussi au lancement du client (rattrapage immediat, sans attendre un titre de sauvegarde). 1 : pas encore releve (titre / deduction) ; 8 n'apparait
# jamais dans un titre quand la 7 est livree ensuite.
EARLY_ORDER_FLAGS: typing.Dict[int, str] = {
    2: "f9db6f9623b4341aa6e7a998709c2fd4",
    3: "640537e9d01f355ba3d8a6d269b57d1f",
    4: "19af8d70ab483b208555c9069e5d62ee",
    5: "1ed9b4217ab23a12b89c2c36f85f5a72",
    6: "1f0fa33104663497a94f4578c5786912",
    7: "424c79d1283130afafafd81fb857272d",
    8: "d55e235620d337d78b67144532785659",
    9: "89e67a16afac37c1b8f2345fa193da31",
    10: "0f77238620cb326398ddea1eaeb61f39",
}


# Drapeaux de fin des commandes 11 a 60 : cles retrouvees DANS LES FICHIERS DU JEU (ds/mission/main_sub_mission/<mission>/<mission>.core de la copie de l'auteur,
# 21/11) : la cle est l'identifiant de la phrase d'OBJECTIF FINAL de la mission (texte dans localized/sentences/ds_ui/ds_mission/simpletext). Verifie sur les 17 cles deja
# relevees en jeu, puis sur la n°14 (cle creee 6 s apres la livraison) et la n°15 (4 objectifs, seule la cle du dernier est creee a la validation finale ; les etapes intermediaires ont leur cle a 1 puis 0). On garde les missions a UN SEUL objectif candidat et celles dont les objectifs se classent sans doute par le texte
# (ramasser / recuperer, PUIS livrer : le fichier ne donne pas l'ordre, mais le dernier objectif est la livraison, comme sur les 7 cas connus a plusieurs objectifs) ;
# les autres (objectifs ambigus) restent detectees par titre / memoire. Commandes non listees : 1 (et les n°>= 71).
DECIMA_ORDER_FLAGS: typing.Dict[int, str] = {
    11: "9ad18b19569b36248a33178c6c93e034",  # VALIDE en jeu (22/11 16:02 : retrouvee a 0 au lancement sur une sauvegarde apres la n°11)
    12: "3f46276477fb39a193163641657d4094",  # objectif final deduit du texte (ramasser/recuperer puis livrer), pas encore rejoue
    13: "cee7144f0ae93d51b6e9b7abbd80beae",
    14: "b95c24ee2979331a99b902762b0a16fa",  # VALIDE en jeu (21/11 20:49:53)
    15: "dd379b3c31203672a7fcda1b9cb60867",  # VALIDE en jeu (21/11 21:18:50, objectif final « Recycle chiral crystals » ; les 3 etapes precedentes ont chacune leur cle, a 1 puis 0)
    16: "2075e5df6eb33f9b8af0573b37f472cb",
    17: "3acb305ea0e4390aaadce252f8550bfc",
    18: "9e376d626c7d3dea8d32a062b594bcb7",
    19: "595d777a27c43db982c5776069145d93",
    20: "4ffb58b96e2f37a4ac442d0f350aadc7",
    21: "6931bac5779f39dd8fbb9b0e638d6cee",
    22: "1cb99a8b4f943bf68b3d7c8b061fddb6",  # objectif final deduit du texte (ramasser/recuperer puis livrer), pas encore rejoue
    23: "f2433ddd8bf531ca8867c17c93e370d1",  # objectif final deduit du texte (ramasser/recuperer puis livrer), pas encore rejoue
    24: "3057baa388313d4592bcdf558f4ad7a7",
    25: "27b284671828385a9dd6e1f382af6911",
    26: "c47bf77798a037ee8534d0058905f93b",  # VALIDE en jeu (21/11 21:39:43, cle de la mission 00700 creee a la livraison)
    27: "46609effb6eb310381fe3f55842ac3fc",  # VALIDE en jeu (22/11 16:03:11, creee a 0 a la livraison)
    28: "45d9222a29f53d169f26da034b0c0cb8",  # VALIDE en jeu (22/11 16:10:34, creee a 0 a la livraison)
    29: "4ac395687f4f3036b3c27106174717d9",  # VALIDE en jeu (22/11 16:08:59 -> 16:09:19) : AUCUNE cle n'est creee a 0 ; « Upgrade the safe house » (cle finale) passe a 1 a la livraison puis a 0 a l'ecran de resultat (l'etape « Build a safe house », d4715a80, passe aussi a 0) -> valeur 0 exigee
    30: "98b9b8854e3d37c88b40f12088406ee3",
    31: "dbe8209364813f3e909788dd89ad4cd1",
    32: "eb03497ed1d9305e87bd36811b685ff2",  # objectif final deduit du texte (ramasser/recuperer puis livrer), pas encore rejoue
    33: "87b31b59810133bda06a9e8a9cc8f5c5",
    34: "d3bd74c3c0b233e8aab0d4fe1a4437d8",
    35: "38c480623cf935aba17662b9c5075dec",
    36: "328884e86c5e31f2a6f497f7fb44f238",  # objectif final deduit du texte (ramasser/recuperer puis livrer), pas encore rejoue
    37: "3d2e48d3491a39e4b8e3b711a5b0833d",
    38: "a42c2ea3968832b4b05564df4e50a94b",  # VALIDE en jeu (21/11 22:33:34 : cle CREEE a 0 a la livraison ; les 2 autres candidats (7a2fe706, 6cdcc269) sont des etapes, a 3 puis 0)
    39: "ccecd94dccc23c53adde159b9846af71",  # VALIDE en jeu (21/11 22:43:00) : AUCUNE cle n'est creee a la validation finale ; la derniere etape (« Trouvez l'homme mysterieux ») passe a 1 puis a 0 a la fin -> valeur 0 exigee
    40: "c5ab755816da3dfd86e43a9aa6a369bd",  # VALIDE en jeu (22/11 09:52:27 : pizza, cle creee a 0 a la livraison ; confirme l'ordre croissant des missions de pizza)
    41: "4d3f85fab3d2396085cdd6b8eaebea62",  # VALIDE en jeu (22/11 09:54:48, creee a 0 a la livraison)
    42: "92a68b85960231f382dd25dc009469f2",  # VALIDE en jeu (22/11 09:50:11 : objectif final deduit du texte « Deliver all four containers » ; l'etape « Collect » (71080414) passe a 1 puis 0)
    43: "5d85d97d29a1323b8d5e681f558bcf04",  # VALIDE en jeu (22/11 09:57:55, creee a 0 a la livraison)
    44: "6e43dedf20d5392fa56f90affa311551",  # VALIDE en jeu (22/11 10:00:56, creee a 0 a la livraison)
    45: "64d85717e290380c898ad20e72c23b34",  # pizza : missions 00710 / 00720 / 00730 / 00740 attribuees dans l'ordre croissant (la 00700 = n°26 est validee), pas encore rejouee
    46: "86f3dd70af4e3001ad977a2d65fd52ad",  # VALIDE en jeu (22/11 10:04:07, creee a 0 a la livraison)
    47: "c7f7cec2ba103bab8a61ed6f6c0ab7ab",  # VALIDE en jeu (22/11 10:33:23, creee a 0 a la livraison)
    48: "9da69a44d1ca34dea1423a3289e401a5",  # VALIDE en jeu (22/11 10:30:01, creee a 0 a la livraison)
    49: "7835eba730e2301ea5ec740ac4408031",  # VALIDE en jeu (22/11 10:35:54, creee a 0 a la livraison)
    50: "59bdb53f4fd7312fab7e833db15c54eb",  # VALIDE en jeu (22/11 10:38:26, creee a 0 a la livraison ; l'etape intermediaire bebf662f passe a 1 puis 0)
    51: "6abeef8c6fd333c4888a5a5b32f49571",  # VALIDE en jeu (22/11 10:41:12, creee a 0 a la livraison)
    52: "df117a304f79332d8c6deca7e83af8d0",  # VALIDE en jeu (22/11 10:44:48, creee a 0 a la livraison ; l'etape intermediaire f4361f5f passe a 1 puis 0)
    53: "1e0a0125c9203b98bdc1d22b55869fec",  # VALIDE en jeu (22/11 10:49:34, creee a 0 a la livraison)
    54: "27e3ca6834203342b0a8f246bac84642",  # VALIDE en jeu (22/11 11:00:46) : AUCUNE cle n'est creee a la fin (comme la 39) ; 4 etapes (86dfa5bf, 4833c9b4, 435bd75c, 27e3ca68) passent a 1 puis a 0 ensemble -> on surveille la derniere (« Vaincre l'homme mysterieux »), valeur 0 exigee
    55: "a7832327bf0d3e4aabaf815b00f3f8d4",  # VALIDE en jeu (22/11 11:04:12, creee a 0 a la livraison)
    56: "9b2b7df7485136079a6e148fc37c320a",  # objectif final deduit du texte (ramasser/recuperer puis livrer), pas encore rejoue
    57: "caf3899bffd63825aaa2e8a909e83425",  # pizza : missions 00710 / 00720 / 00730 / 00740 attribuees dans l'ordre croissant (la 00700 = n°26 est validee), pas encore rejouee
    58: "8ffd1692d72534fa8acd6f27d207f05a",
    59: "c29c74fcdc1e379ab707b68ddb26cc2a",
    60: "1ce82f7acf933e44bd7aeaf88d667a3b",  # objectif final deduit du texte (ramasser/recuperer puis livrer), pas encore rejoue
    66: "9d5270ef18663b4eba568c909f81bab8",  # pizza : missions 00710 / 00720 / 00730 / 00740 attribuees dans l'ordre croissant (la 00700 = n°26 est validee), pas encore rejouee
    69: "9bf7a4f853cc38cf8409d12a2d7a3b28",  # VALIDE en jeu (22/11 15:07:20 -> 15:25:58) : AUCUNE cle n'est creee a la fin ; 2 etapes (b724c5f6 a 15:06:40, 9bf7a4f8 a 15:07:20) restent a 1 jusqu'a l'ecran de resultat, puis passent a 0 -> derniere etape surveillee, valeur 0 exigee
}


# La cle de la 3 est creee A 1 au debut de la cinematique de livraison puis passe a 0 a l'ouverture de l'ecran de resultat (releves 21/11 17:40:06 -> 17:40:50 et
# rejeu 18:22:03 -> 18:23:09, aucune autre commande ne la touche) : la commande n'est terminee que lorsque la cle est a 0.
EARLY_FLAG_NEEDS_ZERO = frozenset({3})


def flag_orders(table: typing.Optional[typing.Dict[str, int]], done: typing.Iterable[int] = ()) -> typing.List[int]:
    """Commandes dont le drapeau de fin est present dans la table des compteurs (`table` : cle hexadecimale -> valeur) et pas encore enregistrees (`done`).
    Pour les commandes de DECIMA_ORDER_FLAGS (et la 3), la valeur doit etre 0 : une etape intermediaire est a 1 jusqu'a la validation finale (n°39 : aucune cle n'est creee a la fin,
    seule la derniere etape retombe de 1 a 0) ; sur tous les releves (103 sauvegardes), ces cles valent toujours 0 une fois la commande terminee."""
    if not table:
        return []
    done = set(done)
    return [n for n, k in sorted({**DECIMA_ORDER_FLAGS, **EARLY_ORDER_FLAGS}.items()) if k in table and n not in done and (table[k] == 0 or (n not in EARLY_FLAG_NEEDS_ZERO and n not in DECIMA_ORDER_FLAGS))]


SIGNATURE_GRACE = 15.0          # une fin de commande plus recente que cela n'est pas encore « orpheline » (le titre n'est lu que quelques secondes apres l'ecriture ; releve 19/11 : 48 a 77 s apres la fin)


def unmatched_signatures(sigs: typing.List[float], now: float, n_new: int, from_counter: bool = False) -> typing.Tuple[typing.List[float], int]:
    """Fins de commande reconnues dans les compteurs (`sigs`, heures) et `n_new` commandes principales qui viennent d'etre identifiees (titre en memoire,
    sauvegarde, compteur). Renvoie (signatures conservees, nombre de fins de commande restees sans identification). Un titre ne designe que la DERNIERE commande
    terminee avant l'enregistrement : les fins plus anciennes (de plus de SIGNATURE_GRACE s) qui restent apres avoir associe les `n_new` plus recentes n'ont
    jamais ete identifiees (releve 19/11 : la 63, terminee avant la 64 sans enregistrement entre les deux). Une identification par compteur (62) retire simplement
    la signature correspondante."""
    if n_new <= 0:
        return sigs, 0
    if from_counter:
        return sigs[:max(0, len(sigs) - n_new)], 0
    old = sorted(t for t in sigs if now - t >= SIGNATURE_GRACE)
    recent = [t for t in sigs if now - t < SIGNATURE_GRACE]
    left = old[:max(0, len(old) - n_new)]
    return recent, len(left)


def apply_trap(memory, spec: dict) -> typing.Tuple[str, typing.Optional[typing.Tuple[float, float]]]:
    """Applique un piege decrit dans memory_map["traps"]. Renvoie ("ok", (avant, apres)), ("wait", None) si le joueur
    n'est pas lisible (menu, chargement) ou ("fail", None) si la valeur visee est incoherente (piege abandonne)."""
    if not memory.player_ready():
        return "wait", None
    delta = float(spec.get("delta", 0.0))
    floor, ceil = spec.get("floor"), spec.get("ceil")
    if "of" in spec:
        ref = memory.read_player_field(spec["of"])
        if ref is None or ref <= 0:
            return "fail", None
        if "frac" in spec:
            delta = float(spec["frac"]) * ref
        if "floor_frac" in spec:
            floor = float(spec["floor_frac"]) * ref
        if "ceil_frac" in spec:
            ceil = float(spec["ceil_frac"]) * ref
    res = memory.adjust_player(spec["field"], delta, floor, ceil)
    return ("ok", res) if res else ("fail", None)


def apply_effects(memory, spec) -> typing.Tuple[str, typing.List[typing.Tuple[str, typing.Optional[typing.Tuple[float, float]]]]]:
    """Applique un effet (dict) ou plusieurs (liste de dicts). ("wait", []) si le joueur est illisible ; sinon ("ok", [(champ, (avant, apres))...])
    si au moins un effet a ete applique, ("fail", []) sinon."""
    specs = spec if isinstance(spec, list) else [spec]
    if not memory.player_ready():
        return "wait", []
    done = []
    for s in specs:
        st, res = apply_trap(memory, s)
        if st == "ok":
            done.append((s["field"], res))
    return ("ok", done) if done else ("fail", [])


def death_step(vitals: typing.Optional[typing.Tuple[float, float]], alive_polls: int, pending: bool,
               now: float, suppress_until: float) -> typing.Tuple[typing.Optional[str], int, bool, float]:
    """Logique DeathLink pure. Renvoie (action, alive_polls, pending, suppress_until), action = "kill" | "send" | None.

    - kill : un DeathLink recu attend et le joueur est vivant -> on le tue, et on ignore sa mort pendant 20 s.
    - send : le joueur etait vivant sur 2 lectures consecutives puis sa vie tombe a 0 -> on previent les autres (30 s de repit).
    """
    if vitals is None:                       # menu, chargement : on ne decide rien
        return None, 0, pending, suppress_until
    hp, _ = vitals
    if hp > 0.5:
        if pending:
            return "kill", 0, False, now + 20.0
        return None, alive_polls + 1, pending, suppress_until
    # mort en cours
    if alive_polls >= 2 and now >= suppress_until:
        return "send", 0, False, now + 30.0
    return None, 0, False, suppress_until   # deja mort (ou mort provoquee) : un DeathLink en attente est caduc


async def _game_watcher_loop(ctx: DeathStrandingContext) -> None:
    grants = ctx.map.get("item_grants", {})
    loop = asyncio.get_running_loop()
    last_likes_poll = 0.0
    last_order_poll = 0.0
    last_standard_poll = 0.0
    last_types_poll = 0.0
    last_watch_poll = 0.0
    last_table_scan = -1e9
    last_title_poll, last_title_full, title_running = 0.0, -1e9, False
    table_scan_running = False
    table_scan_partial = 0         # essais rapproches (30 s) apres une signature trouvee mais une table rejetee (chargement en cours ?)
    table_scan_fails = 0           # recherches de la table sans resultat de suite : espace les suivantes (2 min, 4, 8, puis 10 min)
    while not ctx.exit_event.is_set():
        await asyncio.sleep(0.5)
        if ctx.slot is None:
            continue

        if not ctx.backend.attached():
            ctx.backend.attach()

        # 1. Commandes terminees : lues directement en memoire (titre du point de controle) et par les cles de fin de commande
        if ctx.settings.get("memory_titles", True) and not title_running and ctx.backend.attached() \
                and loop.time() - last_title_poll >= 4.0:
            last_title_poll = loop.time()
            # sans zone connue : nouvel essai complet de plus en plus espace (1 a 10 min apres la FIN du precedent) ; avec zone : rescan complet toutes les 4 min
            # au cas ou le jeu ecrive ailleurs ; tout de suite quand un compteur de livraisons bouge (force / rafale)
            full = title_scan_due(loop.time(), ctx.title_zones, last_title_full, ctx.title_full_end, ctx.title_empty_streak, ctx.title_force_full, ctx.title_burst_until, ctx.title_alert_until)
            ctx.title_force_full = False
            if full:
                last_title_full = loop.time()
                if ctx.title_zones is None:
                    logger.info("Main orders: searching memory (up to 1 min the first time)...")
            title_running = True

            async def _titles(full: bool = full) -> None:
                nonlocal title_running
                try:
                    t0 = loop.time()
                    zones = None if full else ctx.title_zones
                    used_hint = False
                    if full and not ctx.title_hint_failed:    # d'abord la zone memorisee de la derniere session, bien plus rapide
                        zones = ctx.hint_windows()
                        used_hint = zones is not None
                    titles, new_zones = await loop.run_in_executor(None, ctx.memory.scan_titles, ctx.completed_words, zones, 600.0, lambda msg: loop.call_soon_threadsafe(logger.debug, msg))
                    if full:
                        ctx.title_zones = new_zones
                        if used_hint and not new_zones:
                            ctx.title_hint_failed = True     # la zone memorisee ne contient plus rien : recherche complete tout de suite
                            ctx.title_force_full = True
                            return
                        if not used_hint and new_zones:
                            ctx.title_hint_failed = False
                        if new_zones:
                            ctx.title_empty_streak = 0
                        elif loop.time() >= ctx.title_burst_until:      # les recherches vides de la rafale (apres une livraison) ne comptent pas
                            ctx.title_empty_streak += 1
                        if new_zones:
                            ctx.update_hint([z[0] for z in new_zones] + [z[0] + z[1] for z in new_zones], margin=256 << 20)
                        all_now = set(getattr(ctx.memory, "last_title_orders", ()))
                        if ctx.title_baselined:      # nouvelle recherche complete : ce qui est apparu entre-temps compte
                            ctx.register_completed_orders([n for n, _ in sorted(titles - ctx.title_seen)], "memory")
                            ctx.infer_from_titles(all_now - ctx.title_seen_all)
                        ctx.title_seen_all |= all_now
                        ctx.title_seen |= set(titles)
                        ctx.title_baselined = True
                        if not new_zones:
                            if not ctx.title_none_logged:
                                ctx.title_none_logged = True
                                logger.info(f"Main orders: no save title in memory for now (search took "
                                            f"{loop.time() - t0:.0f} s): will retry (every 1 to 10 min, and right after each delivery).")
                        else:
                            (logger.debug if ctx.title_active_logged else logger.info)(
                                f"Main orders: memory reading active ({sum(z[1] for z in new_zones) >> 20} MB watched, "
                                f"search took {loop.time() - t0:.0f} s).")
                            ctx.title_active_logged = True
                    else:
                        fresh = sorted(t for t in titles if t not in ctx.title_seen)
                        ctx.title_seen |= set(titles)
                        # les zones suivent les points de controle les plus recents ; si on n'en voit plus, on refait une recherche complete
                        ctx.title_zones = new_zones
                        if fresh:
                            ctx.register_completed_orders([n for n, _ in fresh], "memory")
                        all_now = set(getattr(ctx.memory, "last_title_orders", ()))
                        ctx.infer_from_titles(all_now - ctx.title_seen_all)
                        ctx.title_seen_all |= all_now
                except Exception as e:
                    logger.warning(f"Reading titles from memory: {e}")
                finally:
                    if full:
                        ctx.title_full_end = loop.time()
                    title_running = False
            Utils.async_start(_titles())
        released = ctx.save_checks
        if ctx.slot_data.get("episode_gating"):
            received = {int(m.group(1)) for m in (re.fullmatch(r"Episode (\d+) Access", ctx.item_names.lookup_in_game(i.item)) for i in ctx.items_received) if m}
            received |= {int(m.group(1)) for m in (re.fullmatch(r"Episode (\d+) Access", n) for n in ctx.slot_data.get("starting_items", [])) if m}
            mode = ctx.slot_data.get("episode_gating_mode") or "sequential"
            held = episodes_held(ctx.save_checks - ctx.checked_locations, received, mode=mode)
            if held != ctx.held_codes:
                for code in sorted(held - ctx.held_codes - ctx.held_logged):
                    ep = EPISODE_OF_LOCATION[code]
                    missing = [e for e in episodes_needed(ep, mode) if e not in received]
                    logger.info(f"Check held back (missing items: {', '.join(f'Episode {e} Access' for e in missing)}): {ctx.location_names.lookup_in_game(code)}")
                    ctx.held_logged.add(code)
                for code in sorted(ctx.held_codes - held):
                    logger.info(f"Check released: {ctx.location_names.lookup_in_game(code)}")
                ctx.held_codes = held
                ctx.save_progress()
            released = ctx.save_checks - held
        to_send, unknown = plan_location_sends(ctx.manual_checks | released | ctx.likes_checks | ctx.order_checks | ctx.standard_checks | ctx.type_checks["bot"], ctx.checked_locations,
                                               ctx.server_locations, ctx.sent_at, loop.time())
        for code in unknown:
            if code not in ctx.warned_unknown:
                ctx.warned_unknown.add(code)
                logger.warning(f"Location {code} does not exist in the hosted game: the seed was probably generated "
                               "with another version of the APWorld. Regenerate and restart the game.")
        if to_send:
            await ctx.send_msgs([{"cmd": "LocationChecks", "locations": to_send}])
            for code in to_send:
                ctx.sent_at[code] = loop.time()

        # 2. Items recus : l'index n'avance que si l'item a bien ete applique
        while ctx.applied_index < len(ctx.items_received):
            item = ctx.items_received[ctx.applied_index]
            name = ctx.item_names.lookup_in_game(item.item)
            grant = grants.get(name)
            if isinstance(grant, dict) and "stock" in grant:
                targets = ctx.stock_targets_for(ctx.applied_index)
                if ctx.memory.stock_base() is None:
                    if ctx._warned_item != ctx.applied_index:
                        logger.info(f"Waiting for the game to apply: {name}")
                        ctx._warned_item = ctx.applied_index
                    break
                results = [ctx.memory.add_stock(f, grant["stock"], int(grant["amount"])) for f in targets]
                logger.info(f"Item applied: {name} (+{grant['amount']} {grant['stock']} -> "
                            + ", ".join(f"{f} : {r}" for f, r in zip(targets, results)) + ")")
            elif isinstance(grant, dict) and "likes" in grant:
                if int(ctx.slot_data.get("likes_checks", 0)) > 0 and "baseline" not in ctx.likes_state:
                    if ctx._warned_item != ctx.applied_index:   # la base des paliers doit etre fixee avant d'ajouter des likes
                        logger.info(f"Waiting for the likes milestone baseline to apply: {name}")
                        ctx._warned_item = ctx.applied_index
                    break
                new_likes = ctx.memory.add_likes(grant["likes"], int(grant["amount"]))
                if new_likes is None:
                    if ctx._warned_item != ctx.applied_index:
                        logger.info(f"Waiting for the game to apply: {name}")
                        ctx._warned_item = ctx.applied_index
                    break
                ctx.likes_state["granted"] = int(ctx.likes_state.get("granted", 0)) + int(grant["amount"])
                logger.info(f"Item applied: {name} ({grant['amount']:+d} likes {grant['likes']} -> {new_likes})")
            elif name in ctx.map.get("traps", {}) or name in ctx.map.get("boosts", {}):
                is_trap = name in ctx.map.get("traps", {})
                status, done = apply_effects(ctx.memory, (ctx.map["traps"] if is_trap else ctx.map["boosts"])[name])
                if status == "wait":
                    if ctx._warned_item != ctx.applied_index:
                        logger.info(f"Waiting for the game to apply: {name}")
                        ctx._warned_item = ctx.applied_index
                    break
                label = "Trap" if is_trap else "Effect"
                if status == "ok":
                    logger.info(f"{label} applied: {name} (" + ", ".join(f"{f} : {r[0]:.0f} -> {r[1]:.0f}" for f, r in done) + ")")
                else:
                    logger.warning(f"{label} skipped: {name} (inconsistent game value, see /ds_effect)")
            elif isinstance(grant, dict):
                new_qty = ctx.memory.add_resource(grant["resource"], int(grant["amount"]))
                if new_qty is None:
                    if ctx._warned_item != ctx.applied_index:
                        logger.info(f"Waiting for the game to apply: {name}")
                        ctx._warned_item = ctx.applied_index
                    break
                logger.info(f"Item applied: {name} ({grant['amount']:+d} {grant['resource']} -> {new_qty})")
            elif re.fullmatch(r"Episode \d+ Access", name or ""):
                logger.info(f"Item received: {name} (no effect in the game itself; releases held checks if episode_gating is on)")
            else:
                logger.info(f"Item received (no in-game effect): {name}")
            ctx.applied_index += 1
            ctx.save_progress()

        # 2b. DeathLink : mort recue -> tue le joueur ; mort du joueur -> previent les autres
        if ctx.slot_data.get("death_link"):
            action, ctx.alive_polls, ctx.death_pending, ctx.death_suppress_until = death_step(
                ctx.memory.read_vitals(), ctx.alive_polls, ctx.death_pending, loop.time(), ctx.death_suppress_until)
            if action == "kill":
                if ctx.memory.kill_player():
                    logger.info("DeathLink received: Sam died.")
                else:
                    ctx.death_pending = True
            elif action == "send":
                await ctx.send_death(f"{ctx.player_names.get(ctx.slot, 'Sam')} died in Death Stranding.")

        # 2c. Paliers de likes (optionnels) : gain organique = total - base - likes accordes par des objets
        step, count = int(ctx.slot_data.get("likes_step", 0)), int(ctx.slot_data.get("likes_checks", 0))
        if count > 0 and step > 0 and loop.time() - last_likes_poll >= SAVE_POLL_SECONDS:
            last_likes_poll = loop.time()
            lk = ctx.memory.read_likes()
            if lk is not None:
                total = lk[0] + lk[1]
                ctx.likes_history = (ctx.likes_history + [total])[-5:]
                if "baseline" not in ctx.likes_state:
                    if not likes_baseline_ready(ctx.likes_history, ctx.memory.read_vitals() is not None):
                        continue_likes = False
                    else:
                        ctx.likes_state.update(baseline=total, granted=0)
                        ctx.save_progress()
                        logger.info(f"Likes milestones: baseline set to {total} likes (milestone = {step} likes gained).")
                        continue_likes = True
                else:
                    continue_likes = True
                new = set() if not continue_likes else set(likes_milestones(total, int(ctx.likes_state["baseline"]), int(ctx.likes_state.get("granted", 0)), step, count))
                for code in sorted(new - ctx.likes_checks):
                    logger.info(f"Likes milestone reached: {code - 7_771_000} ({(code - 7_771_000) * step} likes gained)")
                ctx.likes_checks |= new

        # 2d. Progression des commandes (optionnelle) : compteur d'etapes de commande ([module+0x7BFA148]+0x168), gain depuis la base
        ostep, ocount = int(ctx.slot_data.get("order_step", 0)), int(ctx.slot_data.get("order_checks", 0))
        if ocount > 0 and ostep > 0 and loop.time() - last_order_poll >= SAVE_POLL_SECONDS:
            last_order_poll = loop.time()
            cur = ctx.memory.read_order_progress()
            if cur is not None:
                ctx.order_history = (ctx.order_history + [cur])[-5:]
                ready = True
                if "baseline" not in ctx.order_state:
                    if likes_baseline_ready(ctx.order_history, ctx.memory.read_vitals() is not None):
                        ctx.order_state["baseline"] = cur
                        ctx.save_progress()
                        logger.info(f"Order progress: baseline set to {cur} (milestone = {ostep} order steps).")
                    else:
                        ready = False
                if ready:
                    new = set(order_progress_milestones(cur, int(ctx.order_state["baseline"]), ostep, ocount))
                    for code in sorted(new - ctx.order_checks):
                        logger.info(f"Order-progress milestone reached: {code - ORDER_PROGRESS_BASE_ID} "
                                    f"({(code - ORDER_PROGRESS_BASE_ID) * ostep} steps)")
                    ctx.order_checks |= new

        # 2e. Commandes standard livrees (optionnel) : cle 17 de la table de statistiques, gain depuis la base
        sstep, scount = int(ctx.slot_data.get("standard_step", 0)), int(ctx.slot_data.get("standard_checks", 0))
        if scount > 0 and sstep > 0 and loop.time() - last_standard_poll >= SAVE_POLL_SECONDS:
            last_standard_poll = loop.time()
            cur = ctx.memory.read_standard_orders()
            if cur is not None:
                ctx.standard_history = (ctx.standard_history + [cur])[-5:]
                ready = True
                if "baseline" not in ctx.standard_state:
                    if likes_baseline_ready(ctx.standard_history, ctx.memory.read_vitals() is not None):
                        ctx.standard_state["baseline"] = cur
                        ctx.save_progress()
                        logger.info(f"Standard orders: baseline set to {cur} (milestone = {sstep} delivery(ies)).")
                    else:
                        ready = False
                if ready:
                    new = set(standard_progress_milestones(cur, int(ctx.standard_state["baseline"]), sstep, scount))
                    for code in sorted(new - ctx.standard_checks):
                        logger.info(f"Standard-orders milestone reached: {code - STANDARD_ORDER_BASE_ID} "
                                    f"({(code - STANDARD_ORDER_BASE_ID) * sstep} delivery(ies))")
                    ctx.standard_checks |= new

        # 2f. Commandes principales et de bot livrees (optionnel) : compteurs nommes du jeu, gain depuis la base
        wanted = {k: (int(ctx.slot_data.get(f"{v[1]}_step", 0)), int(ctx.slot_data.get(f"{v[1]}_checks", 0))) for k, v in ORDER_TYPES.items()}
        if any(step > 0 and cnt > 0 for step, cnt in wanted.values()) and loop.time() - last_types_poll >= SAVE_POLL_SECONDS:
            last_types_poll = loop.time()
            cur = ctx.memory.read_order_types()
            if cur is None and not table_scan_running and (ctx.memory.read_standard_orders() is not None or ctx.memory.read_vitals() is not None) \
                    and (ctx.table_scan_request or loop.time() - last_table_scan >= min(120.0 * 2 ** table_scan_fails, 600.0)):
                ctx.table_scan_request = False
                # les chaines de pointeurs ne marchent plus (redemarrage, autre sauvegarde) : recherche de la table par sa signature, en arriere-plan
                last_table_scan = loop.time()
                table_scan_running = True
                logger.info("Order counters: searching memory for the table (up to a few minutes)...")

                async def _scan() -> None:
                    nonlocal table_scan_running, table_scan_fails, last_table_scan, table_scan_partial
                    try:
                        hint = ctx.hint_windows()
                        base = await loop.run_in_executor(None, ctx.memory.scan_named_table, 240.0, None, hint) if hint else None
                        if base is None:
                            base = await loop.run_in_executor(None, ctx.memory.scan_named_table)
                        if base:
                            ctx.update_hint([base])
                        table_scan_fails = 0 if base else min(table_scan_fails + 1, 3)
                        table_scan_partial = 0 if base else table_scan_partial
                        if not base and getattr(ctx.memory, "scan_hits", 0) and table_scan_partial < 6:
                            # la signature est la mais la table est rejetee : probablement encore en cours de chargement (sauvegarde chargee a l'instant) -> nouvel essai dans 30 s
                            table_scan_partial += 1
                            last_table_scan = loop.time() - (min(120.0 * 2 ** table_scan_fails, 600.0) - 30.0)
                        logger.info(f"Order counters: table found (0x{base:X})." if base else
                                    f"Order counters: table not found ({getattr(ctx.memory, 'scan_note', '?')}); will retry.")
                    except Exception as e:
                        logger.warning(f"Counter table search: {e}")
                    finally:
                        table_scan_running = False
                Utils.async_start(_scan())
            bot_missing = cur is not None and cur.get("bot") is None
            if bot_missing:
                cur = {**cur, "bot": 0}                  # valeur neutre pour les releves de stabilite ; le bot lui-meme est ignore tant que « total » manque
                if not ctx.bot_was_missing:
                    ctx.bot_was_missing = True
                    logger.info("Counter \"total\" missing from the table (early-game save: the game creates it later): "
                                "bot orders unavailable for now, the other counters are read normally.")
            if cur is not None and not ctx.types_source_logged:
                ctx.types_source_logged = True
                logger.debug(f"Order counters: table read [{ctx.memory.named_counters_report()[1]}].")
            if cur is not None:
                snap = (cur["standard"], cur["main"], cur["bot"])           # valeurs brutes : servent a juger de la stabilite
                if ctx.title_last_main is not None and (cur["main"], cur["bot"]) != ctx.title_last_main:
                    ctx.title_force_full = True      # un compteur de livraisons a bouge : on relit les titres tout de suite
                    ctx.title_empty_streak = 0       # et on repart sur l'attente courte (1 min) apres la rafale
                    ctx.title_alert_until = loop.time() + TITLE_ALERT_SECONDS      # le titre n'arrive qu'au prochain enregistrement : 2,5 a 4 min plus tard
                    ctx.title_burst_until = loop.time() + 90.0      # puis toutes les 4 s pendant 90 s : le jeu ecrit son point de controle un peu apres
                ctx.title_last_main = (cur["main"], cur["bot"])
                named = ctx.memory.read_named_counters()
                raw_now = (named.get("nobot"), named.get("total"), named.get("repair"), cur["standard"]) if named else None
                if raw_now != ctx.raw_logged:
                    if ctx.raw_logged is not None and raw_now is not None:
                        logger.debug(f"[{time.strftime('%H:%M:%S')}] Raw counters: nobot {ctx.raw_logged[0]} -> {raw_now[0]}, total {ctx.raw_logged[1]} -> {raw_now[1]}, "
                                    f"repair {ctx.raw_logged[2]} -> {raw_now[2]}, standard {ctx.raw_logged[3]} -> {raw_now[3]}")
                    ctx.raw_logged = raw_now
                if named and "repair" in named and "total" in named:
                    sig = (named["nobot"], named["total"], named["repair"])
                    if sig != ctx.repair_last:      # releves bruts, sans attendre qu'ils soient stables : la 62 peut etre livree juste apres le lancement du client
                        done, ctx.repair_marks = repair_progress(ctx.repair_last, sig, time.time(), ctx.repair_marks)
                        ctx.repair_last = sig
                        if done:
                            ctx.register_completed_orders([62], "counter")
                ctx.type_history = (ctx.type_history + [snap])[-60:]
                bot_held = False
                if named:
                    try:
                        table = ctx.memory.dump_named_table() or {}
                    except Exception:
                        table = {}
                    keys_now = set(table) if table else None
                    new_names = (keys_now - ctx.bot_hold_keys - {DELIVERY_FLAG_KEY}) if keys_now is not None and ctx.bot_hold_keys is not None else set()
                    new_keys = len(new_names)
                    if 0 < new_keys <= BOT_HOLD_MAX_NEW_KEYS:           # (au-dela : chargement de sauvegarde)
                        for k in new_names:
                            ctx.created_keys[k] = loop.time()
                    ctx.created_keys = {k: t for k, t in ctx.created_keys.items() if loop.time() - t <= 120.0}
                    if keys_now is not None:
                        ctx.bot_hold_keys = keys_now
                    delivery_flag = table.get(DELIVERY_FLAG_KEY, 0) if table else None
                    tot_now = named.get("total")
                    if tot_now is not None:
                        if ctx.bot_last_total is not None and tot_now < ctx.bot_last_total:
                            ctx.bot_rebase_pending = True       # un compteur de livraisons ne diminue pas : une autre sauvegarde (plus ancienne) vient d'etre chargee
                        ctx.bot_last_total = tot_now
                    bot_held = bot_hold_step(ctx.bot_hold_state, loop.time(), named.get("total"), named.get("repair", 0),
                                             table.get(LIKES_STAT_KEY), delivery_flag, new_keys, None if bot_missing else cur["bot"])
                    sig_ta = ctx.bot_hold_state.get("cand_ta")
                    if sig_ta is not None and sig_ta != ctx.sig_last_ta:
                        ctx.sig_last_ta = sig_ta
                        ctx.sig_times.append(time.time())      # fin de commande principale / speciale reperee dans les compteurs
                    # identification par les cles marqueurs : la commande est connue tout de suite, sans attendre le titre du prochain enregistrement
                    for n in sorted(marker_orders(ctx.created_keys, ctx.bot_hold_state.get("total_at"))):
                        if (n, ctx.bot_hold_state.get("total_at")) not in ctx.marker_done:
                            ctx.marker_done.add((n, ctx.bot_hold_state.get("total_at")))
                            ctx.register_completed_orders([n], "marker")
                    got_flags = flag_orders(table, ctx.flag_orders_done)       # drapeaux de fin des premieres commandes : presence = commande terminee
                    if got_flags:
                        ctx.flag_orders_done.update(got_flags)
                        ctx.register_completed_orders(got_flags, "marker")
                    bot_state = ctx.type_state.get("bot", {})
                    if "baseline" in bot_state and not bot_missing:
                        shift = bot_absorb(ctx.bot_hold_state, loop.time(), bot_held, delivery_flag, cur["bot"], int(bot_state["baseline"]))
                        if shift:
                            bot_state["baseline"] = int(bot_state["baseline"]) + shift
                            ctx.save_progress()
                            logger.info(f"Main or special order end recognised in the counters (key created with the total, not a bot delivery): "
                                        f"{shift} bot counter increase(s) dropped (baseline {bot_state['baseline'] - shift} -> {bot_state['baseline']}).")
                    if bot_held and not ctx.bot_hold_logged:
                        ctx.bot_hold_logged = True
                        logger.debug("Bot delivery: confirmation held (main or special order ending).")
                    elif not bot_held:
                        ctx.bot_hold_logged = False
                # le jeu ecrit les compteurs separement et parfois a plusieurs secondes d'intervalle (le compteur total peut avancer seul
                # un moment) : on ne tient compte d'une variation que si les trois valeurs sont restees identiques ~16 s
                stable = len(ctx.type_history) >= 8 and len(set(ctx.type_history[-8:])) == 1
                # pour le bot, le compteur "total" peut rester en avance pendant toute la livraison d'une commande principale :
                # on exige ~90 s sans aucun changement avant de croire a une livraison de bot
                stable_bot = len(ctx.type_history) >= 45 and len(set(ctx.type_history[-45:])) == 1
                # coherence : un compteur de livraisons ne diminue pas. Pendant une livraison, le compteur "total" peut avancer avant le compteur
                # "sans bot" (principales = sans bot - standard baisse, bot = total - sans bot monte) : on attend que le jeu ait fini d'ecrire.
                consistent = True
                if stable:
                    prev = getattr(ctx, "type_prev", None)
                    if prev is not None and (snap[1] < prev[1] or snap[2] < prev[2]) and getattr(ctx, "type_incoherent", 0) < 30:
                        consistent = False
                        ctx.type_incoherent = getattr(ctx, "type_incoherent", 0) + 1
                    else:
                        ctx.type_prev, ctx.type_incoherent = snap, 0
                in_game = ctx.memory.read_vitals() is not None
                for kind, (step, cnt) in wanted.items():
                    if step <= 0 or cnt <= 0:
                        continue
                    if kind == "bot" and bot_missing:
                        continue                         # « total » n'existe pas encore : aucune base, aucun palier de bot
                    if kind == "bot" and not bot_orders_unlocked(ctx.save_checks, ctx.checked_locations, ctx.manual_checks):
                        if not ctx.bot_lock_logged:
                            ctx.bot_lock_logged = True
                            logger.info(f"Bot orders: waiting for Order {BOT_UNLOCK_ORDER} to be completed (no bot order exists before that).")
                        continue
                    ctx.bot_lock_logged = False
                    state = ctx.type_state.setdefault(kind, {})
                    if "baseline" not in state:
                        ready = likes_baseline_ready(ctx.type_history, in_game)
                        if kind == "bot" and ctx.bot_was_missing:
                            ready = ready and stable_bot          # « total » vient d'etre cree : on attend ~90 s que le jeu ait fini d'ecrire les compteurs avant de fixer la base
                        if ready:
                            if kind == "bot":
                                ctx.bot_was_missing = False
                            state["baseline"] = cur[kind]
                            ctx.save_progress()
                            logger.info(f"{ORDER_TYPES[kind][2].capitalize()}: baseline set to {cur[kind]} (milestone = {step} delivery(ies)).")
                        continue
                    if kind == "bot" and ctx.bot_rebase_pending:
                        # la base est memorisee dans la progression du slot, pas dans la sauvegarde du jeu : apres un lancement du client ou le chargement d'une autre sauvegarde,
                        # le compteur peut differer de la base sans qu'aucune livraison de bot n'ait eu lieu (releve 22/11 : « palier 1 » 90 s apres le lancement, sans livraison)
                        ctx.bot_rebase_pending = False
                        if cur[kind] != int(state["baseline"]):
                            logger.info(f"Bot orders: baseline realigned to the loaded save ({state['baseline']} -> {cur[kind]}), no bot delivery counted.")
                            state["baseline"] = cur[kind]
                            ctx.save_progress()
                        continue
                    if not (stable_bot if kind == "bot" else stable) or not consistent or (kind == "bot" and bot_held):
                        continue
                    base_id = ORDER_TYPES[kind][0]
                    new = set(order_type_milestones(base_id, cur[kind], int(state["baseline"]), step, cnt))
                    for code in sorted(new - ctx.type_checks[kind]):
                        logger.info(f"Milestone of {ORDER_TYPES[kind][2]} reached: {code - base_id} ({(code - base_id) * step} delivery(ies))")
                    ctx.type_checks[kind] |= new

        # 2g. Mode recherche (/ds_counters watch) : ecrit chaque changement de la table nommee (lecture seule, coupe par defaut)
        if ctx.counters_watch and loop.time() - last_watch_poll >= 5.0:
            last_watch_poll = loop.time()
            dump = ctx.memory.dump_named_table()
            if dump is not None:
                changes = counters_changes(ctx.counters_watch_last, dump)
                ctx.counters_watch_last = dump
                if changes:
                    known = {bytes.fromhex(c["key"]).hex(): n for n, c in ctx.map.get("named_counters", {}).get("counters", {}).items()}
                    logger.info(f"[{time.strftime('%H:%M:%S')}] {len(changes)} counter(s) changed:")
                    for k, a, b in changes[:30]:
                        delta = f" ({b - a:+d})" if a is not None and b is not None else ""
                        logger.info(f"  {k} : {'absent' if a is None else a} -> {'gone' if b is None else b}{delta}" + (f"   [{known[k]}]" if k in known else ""))
                    if len(changes) > 30:
                        logger.info(f"  ... and {len(changes) - 30} more (save loading?)")

        # 3. Victory: last order of the goal episode
        goal_ep = ctx.slot_data.get("goal_episode", 14)
        last = location_name_to_id[EPISODES[goal_ep][-1]]
        if not ctx.finished and victory_ready(last, ctx.manual_checks, ctx.save_checks, ctx.held_codes):
            ctx.finished = True
            logger.info(f"Goal reached: {EPISODES[goal_ep][-1]} completed, victory sent to the server.")
            await ctx.send_msgs([{"cmd": "StatusUpdate", "status": ClientStatus.CLIENT_GOAL}])


async def game_watcher(ctx: DeathStrandingContext) -> None:
    """Relance la surveillance si elle plante : une exception ne doit jamais l'arreter en silence."""
    import traceback
    last_error = ""
    while not ctx.exit_event.is_set():
        try:
            await _game_watcher_loop(ctx)
            return
        except asyncio.CancelledError:
            raise
        except Exception:
            text = traceback.format_exc()
            if text != last_error:  # une seule fois par erreur differente
                last_error = text
                logger.error("Error in the game watcher (restarting):\n" + text)
            await asyncio.sleep(2.0)


def launch(*launch_args: str) -> None:
    import logging
    for noisy in ("websockets", "websockets.client", "pymem", "asyncio"):
        logging.getLogger(noisy).setLevel(logging.INFO)     # les echanges reseau et la memoire ne sont pas utiles a l'utilisateur
    async def main(args):
        ctx = DeathStrandingContext(args.connect, args.password)
        ctx.auth = args.name
        ctx.server_task = asyncio.create_task(server_loop(ctx), name="ServerLoop")
        if gui_enabled:
            ctx.run_gui()
        ctx.run_cli()
        watcher = asyncio.create_task(game_watcher(ctx), name="GameWatcher")
        await ctx.exit_event.wait()
        ctx.server_address = None
        await ctx.shutdown()
        await watcher

    import colorama
    parser = get_base_parser(description="Death Stranding Client")
    parser.add_argument("--name", default=None)
    parser.add_argument("url", nargs="?", help="Archipelago connection url")
    args = parser.parse_args(launch_args)
    colorama.just_fix_windows_console()
    asyncio.run(main(args))
    colorama.deinit()
