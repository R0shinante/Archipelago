from typing import Any

from BaseClasses import Item, ItemClassification, LocationProgressType, Region, Tutorial
from worlds.AutoWorld import WebWorld, World
from worlds.LauncherComponents import Component, Type, components, launch_subprocess

from .data import BASE_ID, EPISODE_SPHERES, FREE_EPISODE_ACCESS, sphere_of_episode, EPISODE_TITLES, EPISODES, EXTRA_FILLER_ITEMS, EXTRA_FILLER2_ITEMS, EXTRA_FILLER3_ITEMS, EXTRA_FILLER4_ITEMS, EXTRA_TRAP_ITEMS, FILLER_ITEMS, OPTIONAL_ORDERS, TRAP_ITEMS, USEFUL_ITEMS
from .items import DeathStrandingItem, item_name_to_id, item_table
from .locations import (DeathStrandingLocation, likes_location_name, likes_location_table, location_name_to_id, location_table,
                        order_progress_location_name, order_progress_location_table, standard_order_location_name,
                        standard_order_location_table, bot_order_location_name, bot_order_location_table)
from .options import DeathStrandingOptions


def _launch_client(*args: str) -> None:
    from .client import launch
    launch_subprocess(launch, name="DeathStrandingClient", args=args)


components.append(Component("Death Stranding Client", func=_launch_client,
                            component_type=Type.CLIENT, game_name="Death Stranding"))


class DeathStrandingWeb(WebWorld):
    theme = "partyTime"
    tutorials = [Tutorial(
        "Guide de configuration",
        "Comment configurer Death Stranding Director's Cut (PC) avec Archipelago.",
        "Français",
        "setup_fr.md",
        "setup/fr",
        ["Roshinante"],
    ), Tutorial(
        "Setup guide",
        "How to set up Death Stranding Director's Cut (PC) with Archipelago.",
        "English",
        "setup_en.md",
        "setup/en",
        ["Roshinante"],
    )]


class DeathStrandingWorld(World):
    """
    Death Stranding: deliver packages across a devastated America and reconnect it.
    Every main order is a check. The "Episode N Access" items only shape the generation logic (and, with episode_gating, hold back the checks):
    the game itself is not locked, you can progress through the story without having received them.
    """
    game = "Death Stranding"
    web = DeathStrandingWeb()
    options_dataclass = DeathStrandingOptions
    options: DeathStrandingOptions

    item_name_to_id = item_name_to_id
    location_name_to_id = location_name_to_id
    # groupes utilisables dans le YAML (local_items, non_local_items, priority_locations, exclude_locations...)
    item_name_groups = {
        "Episode Access": {f"Episode {e} Access" for e in EPISODES if e != 0},
        "Traps": {*TRAP_ITEMS, *EXTRA_TRAP_ITEMS},
        "Materials": {"Resins", "Metals", "Ceramics", "Chemicals", "Special Alloys"},
        "Equipment": set(USEFUL_ITEMS),
    }
    location_name_groups = {
        "Main Orders": set(location_table),
        "Likes Milestones": set(likes_location_table),
        "Order Progress": set(order_progress_location_table),
        "Standard Orders": set(standard_order_location_table),
        "Bot Orders": set(bot_order_location_table),
    }

    def create_item(self, name: str) -> Item:
        code, cls = item_table[name]
        return DeathStrandingItem(name, cls, code, self.player)

    def generate_early(self) -> None:
        n = self.options.starting_episodes.value
        self.goal_episode = 14 if self.options.goal == 0 else 12
        # seuls les épisodes jusqu'à l'objectif existent dans la partie : sinon (objectif épisode 12) un tirage sur 13 ou 14 serait perdu
        free = [f"Episode {e} Access" for e in FREE_EPISODE_ACCESS if e <= self.goal_episode]     # sphere 1 : donnes au depart
        candidates = [f"Episode {e} Access" for e in sorted(EPISODES) if 0 < e <= self.goal_episode and e not in FREE_EPISODE_ACCESS]
        self.random.shuffle(candidates)
        self.starting_items = free + candidates[:n]

    def create_regions(self) -> None:
        menu = Region("Menu", self.player, self.multiworld)
        self.multiworld.regions.append(menu)
        previous = menu
        regions_by_ep: dict[int, Region] = {}
        for ep in sorted(EPISODES):
            if ep > self.goal_episode:
                break
            region = Region(EPISODE_TITLES[ep], self.player, self.multiworld)
            for loc_name in EPISODES[ep]:
                code, _ = location_table[loc_name]
                location = DeathStrandingLocation(self.player, loc_name, code, region)
                if code - BASE_ID in OPTIONAL_ORDERS:        # commande optionnelle (pizza) : jamais d'objet de progression dessus
                    location.progress_type = LocationProgressType.EXCLUDED
                region.locations.append(location)
            event = DeathStrandingLocation(self.player, f"Episode {ep} reached (event)", None, region)
            event.place_locked_item(DeathStrandingItem(f"Episode {ep} reached", ItemClassification.progression, None, self.player))
            region.locations.append(event)
            self.multiworld.regions.append(region)
            regions_by_ep[ep] = region
            # sphere de l'episode : il exige que tous les episodes du palier precedent soient atteints (profondeur de sphere = numero du palier)
            tier = sphere_of_episode(ep)
            before = [e for e in EPISODE_SPHERES[tier - 2] if e <= self.goal_episode] if tier > 1 else []

            def rule(state, ep=ep, before=tuple(before)):
                return state.has(f"Episode {ep} Access", self.player) and all(state.has(f"Episode {e} reached", self.player) for e in before)
            if ep == 0:
                previous.connect(region, "Debut -> Prologue")
            elif self.options.episode_gating.value == 2:      # mode independent : chaque episode ne depend que de son propre objet
                menu.connect(region, f"Menu -> Episode {ep}", rule)
            else:
                previous.connect(region, f"Episode {ep - 1} -> Episode {ep}", rule)
            previous = region
        # Paliers (likes, progression, standard, bot) : chaque palier k exige le palier k-1 (objet evenement interne). La profondeur de sphere = l'index du
        # palier : le 15 est toujours plus loin que le 1, quel que soit le rythme du joueur. « progression_balancing » ramene alors les objets utiles
        # aux autres joueurs vers les premiers paliers. Aucun lien avec les acces d'episode.
        for label, count, name_fn, table in (
            ("Likes", self.options.likes_checks.value, likes_location_name, likes_location_table),
            ("Order Progress", self.options.order_checks.value, order_progress_location_name, order_progress_location_table),
            ("Standard Orders", self.options.standard_checks.value, standard_order_location_name, standard_order_location_table),
            ("Bot Orders", self.options.bot_checks.value, bot_order_location_name, bot_order_location_table),
        ):
            if count <= 0:
                continue
            region = Region(label, self.player, self.multiworld)
            self.multiworld.regions.append(region)
            menu.connect(region, f"Menu -> {label}")
            for n in range(1, count + 1):
                name = name_fn(n)
                previous_event = f"{label} milestone {n - 1} reached"
                rule = (lambda state, e=previous_event: state.has(e, self.player)) if n > 1 else None
                loc = DeathStrandingLocation(self.player, name, table[name], region)
                event = DeathStrandingLocation(self.player, f"{label} milestone {n} reached (event)", None, region)
                if rule:
                    loc.access_rule = rule
                    event.access_rule = rule
                event.place_locked_item(DeathStrandingItem(f"{label} milestone {n} reached", ItemClassification.progression, None, self.player))
                region.locations.append(loc)
                region.locations.append(event)
        # Événement de victoire
        victory = DeathStrandingLocation(self.player, "Victory", None, previous)
        victory.place_locked_item(DeathStrandingItem("Victory", ItemClassification.progression, None, self.player))
        previous.locations.append(victory)
        self.multiworld.completion_condition[self.player] = lambda state: state.has("Victory", self.player)

    def create_items(self) -> None:
        pool: list[Item] = []
        for ep in sorted(EPISODES):
            if ep == 0 or ep > self.goal_episode:
                continue
            name = f"Episode {ep} Access"
            if name in self.starting_items:
                self.multiworld.push_precollected(self.create_item(name))
            else:
                pool.append(self.create_item(name))

        total_locations = len([l for l in self.multiworld.get_unfilled_locations(self.player)])
        remaining = total_locations - len(pool)

        for name, qty in USEFUL_ITEMS.items():
            for _ in range(qty):
                if remaining <= 0:
                    break
                pool.append(self.create_item(name))
                remaining -= 1

        filler_names = [n for d in (FILLER_ITEMS, EXTRA_FILLER_ITEMS, EXTRA_FILLER2_ITEMS, EXTRA_FILLER3_ITEMS, EXTRA_FILLER4_ITEMS) for n, q in d.items() for _ in range(q)]
        trap_names = [n for d in (TRAP_ITEMS, EXTRA_TRAP_ITEMS) for n, q in d.items() for _ in range(q)]
        trap_count = int(remaining * self.options.trap_percentage.value / 100)
        for _ in range(max(remaining, 0)):
            if trap_count > 0:
                pool.append(self.create_item(self.random.choice(trap_names)))
                trap_count -= 1
            else:
                pool.append(self.create_item(self.random.choice(filler_names)))

        self.multiworld.itempool += pool

    def get_filler_item_name(self) -> str:
        return self.random.choice(list(FILLER_ITEMS))

    def fill_slot_data(self) -> dict[str, Any]:
        return {
            "goal_episode": self.goal_episode,
            "episode_gating": bool(self.options.episode_gating.value),
            "episode_gating_mode": ("off", "sequential", "independent")[self.options.episode_gating.value],
            "starting_items": list(self.starting_items),
            "death_link": bool(self.options.death_link.value),
            "likes_checks": self.options.likes_checks.value,
            "likes_step": self.options.likes_step.value,
            "order_checks": self.options.order_checks.value,
            "order_step": self.options.order_step.value,
            "standard_checks": self.options.standard_checks.value,
            "standard_step": self.options.standard_step.value,
            "bot_checks": self.options.bot_checks.value,
            "bot_step": self.options.bot_step.value,
            "location_to_episode": {str(code): ep for code, ep in
                                    (location_table[n] for n in location_table)},
        }
