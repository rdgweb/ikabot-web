import re
from urllib.parse import urlencode

from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.paginator import Paginator
from django.db.models import BigIntegerField, Count, ExpressionWrapper, F, Max, Min, Q
from django.http import Http404, HttpResponseRedirect, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.views import View
from django.utils.decorators import method_decorator
from django.views.decorators.gzip import gzip_page
from django.views.generic import TemplateView

from apps.accounts.models import GameAccount

from .models import WorldDump, WorldDumpCity, WorldDumpIsland, WorldDumpPlayer
from .services.shared_map import newest, rows_of, shared_map, shared_maps
from apps.jobs.services.eligibility import enabled_game_accounts


class WorldIntelBaseView(LoginRequiredMixin, TemplateView):
    active_tab = "players"

    def _game_accounts(self):
        return (
            GameAccount.objects.select_related("account")
            .filter(enabled_game_accounts())
            .order_by("name", "server_id")
        )

    def _selected_game_account(self):
        ga_id = str(self.request.GET.get("ga") or "").strip()
        if not ga_id:
            return None
        return self._game_accounts().filter(pk=ga_id).first()

    def _selected_dump(self):
        dump_id = str(self.request.GET.get("dump") or "").strip()
        qs = WorldDump.objects.select_related("account", "game_account")
        selected_ga = self._selected_game_account()
        if selected_ga:
            qs = qs.filter(game_account=selected_ga)
        if dump_id:
            selected = qs.filter(pk=dump_id).first() or shared_map(self.request.organization, dump_id)
            if selected:
                return selected
        return self._or_shared(qs.order_by("-captured_at").first(), selected_ga)

    def _or_shared(self, own, selected_ga=None):
        """N-423: the map in use: the shared one while it is newer than the organization's own."""
        organization = self.request.organization
        server_id = selected_ga.server_id if selected_ga else own.game_account.server_id if own and own.game_account else ""
        if server_id:
            return newest(organization, server_id, own) if own or selected_ga else own
        return own or next(iter(shared_maps(organization)), None)

    def _dump_choices(self, selected_ga):
        qs = WorldDump.objects.select_related("game_account").order_by("-captured_at")
        if selected_ga:
            qs = qs.filter(game_account=selected_ga)
        return [*shared_maps(self.request.organization, selected_ga.server_id if selected_ga else ""), *qs[:30]]

    def _base_context(self):
        selected_ga = self._selected_game_account()
        selected_dump = self._selected_dump()
        return {
            "active_tab": self.active_tab,
            "game_accounts": self._game_accounts(),
            "selected_game_account": selected_ga,
            "selected_dump": selected_dump,
            "dump_choices": self._dump_choices(selected_ga),
            "dump_job_create_url": "/jobs/new/?action=602" + (f"&ga={selected_ga.pk}" if selected_ga else ""),
        }

    @staticmethod
    def _monitor_url(game_account, island_ids):
        if not game_account or not island_ids:
            return ""
        params = urlencode(
            {
                "ga": str(game_account.pk),
                "action": "601",
                "input_monitor_mode": "islands",
                "input_extra_island_ids": ",".join(island_ids),
            }
        )
        return f"/jobs/new/form/?{params}"


class WorldDumpListView(WorldIntelBaseView):
    template_name = "worldintel/dumps.html"
    active_tab = "dumps"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        base = self._base_context()
        ctx.update(base)
        dumps = WorldDump.objects.select_related("account", "game_account").order_by("-captured_at")
        if base["selected_game_account"]:
            dumps = dumps.filter(game_account=base["selected_game_account"])
        ctx["dumps"] = [*shared_maps(self.request.organization, base["selected_game_account"].server_id
                                     if base["selected_game_account"] else ""), *dumps[:100]]
        return ctx


class WorldDumpDeleteView(LoginRequiredMixin, View):
    def post(self, request, pk):
        dump = get_object_or_404(WorldDump, pk=pk)
        dump.delete()
        return HttpResponseRedirect(reverse("worldintel:dumps"))


class WorldPlayerListView(WorldIntelBaseView):
    template_name = "worldintel/players.html"
    active_tab = "players"

    def get_template_names(self):
        htmx = getattr(self.request, "htmx", None)
        # Return partial only for inline HTMX updates (not boosted navigation)
        if htmx and not getattr(htmx, "boosted", False):
            return ["worldintel/partials/players_table.html"]
        return [self.template_name]

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        base = self._base_context()
        ctx.update(base)
        current_dump = base["selected_dump"]
        q = str(self.request.GET.get("q") or "").strip()
        limit = min(250, max(25, int(str(self.request.GET.get("limit") or "100")) if str(self.request.GET.get("limit") or "").isdigit() else 100))
        page_num = max(1, int(str(self.request.GET.get("page") or "1")) if str(self.request.GET.get("page") or "").isdigit() else 1)
        ctx["q"] = q
        ctx["limit"] = limit
        ctx["limit_choices"] = [50, 100, 150, 250]
        if not current_dump:
            ctx["players"] = []
            ctx["has_scores"] = False
            ctx["page_obj"] = None
            return ctx

        # Try WorldDumpPlayer first (has scores)
        players_qs = WorldDumpPlayer.objects.filter(dump=current_dump)
        has_scores = players_qs.exists()

        # "87:84" (or "[87:84]"): the players with a city on that island
        coords = re.fullmatch(r"\[?\s*(\d{1,3})\s*:\s*(\d{1,3})\s*\]?", q) if q else None
        island_owner_ids = None
        if coords:
            x, y = int(coords.group(1)), int(coords.group(2))
            island = WorldDumpIsland.objects.filter(dump=current_dump, x=x, y=y).first()
            island_owner_ids = set(
                WorldDumpCity.objects.filter(dump=current_dump, type="city", island__x=x, island__y=y)
                .values_list("owner_id", flat=True)
            )
            ctx["island_filter"] = {"x": x, "y": y, "name": island.name if island else "",
                                    "resource": island.resource_name if island else "",
                                    "miracle": island.miracle_name if island else ""}

        if has_scores:
            players_qs = players_qs.annotate(
                score_sum=ExpressionWrapper(
                    F("building_score") + F("research_score") + F("army_score"),
                    output_field=BigIntegerField(),
                )
            )
            if island_owner_ids is not None:
                players_qs = players_qs.filter(owner_id__in=island_owner_ids)
            elif q:
                players_qs = players_qs.filter(
                    Q(owner_name__icontains=q) | Q(ally_tag__icontains=q)
                )
            sort = str(self.request.GET.get("sort") or "rank")
            order_map = {
                "rank": "world_rank",
                "total": "-score_sum",
                "building": "-building_score",
                "army": "-army_score",
                "research": "-research_score",
                "cities": "-city_count",
                "name": "owner_name",
            }
            players_qs = players_qs.order_by(order_map.get(sort, "world_rank"))
            ctx["sort"] = sort
        else:
            # Fallback: aggregate from cities
            cities_qs = WorldDumpCity.objects.filter(dump=current_dump, type="city")
            if island_owner_ids is not None:
                cities_qs = cities_qs.filter(owner_id__in=island_owner_ids)
            elif q:
                cities_qs = cities_qs.filter(
                    Q(owner_name__icontains=q)
                    | Q(ally_tag__icontains=q)
                    | Q(name__icontains=q)
                )
            players_qs = (
                cities_qs.values("owner_id", "owner_name", "ally_tag")
                .annotate(city_count=Count("id"), island_count=Count("island_id", distinct=True))
                .order_by("-city_count", "owner_name")
            )
            ctx["sort"] = "cities"

        paginator = Paginator(players_qs, limit)
        page_obj = paginator.get_page(page_num)
        ctx["players"] = list(page_obj.object_list)
        ctx["page_obj"] = page_obj
        ctx["has_scores"] = has_scores
        ctx["sort_options"] = [
            ("Rank", "rank"), ("Pontos", "total"), ("Construção", "building"), ("Exército", "army"),
            ("Pesquisa", "research"), ("Cidades", "cities"), ("Nome", "name"),
        ]

        # Actual city counts for this page (WorldDumpPlayer.city_count can be stale)
        if has_scores and ctx["players"]:
            page_owner_ids = [p.owner_id for p in ctx["players"] if p.owner_id]
            if page_owner_ids:
                actual_counts = dict(
                    WorldDumpCity.objects.filter(
                        dump=current_dump, owner_id__in=page_owner_ids, type="city"
                    )
                    .values("owner_id")
                    .annotate(c=Count("id"))
                    .values_list("owner_id", "c")
                )
                for player in ctx["players"]:
                    player.actual_city_count = actual_counts.get(player.owner_id, player.city_count)

        # Vacation/inactive state sets for player list icons
        player_list = ctx["players"]
        owner_ids = [
            (p.owner_id if hasattr(p, "owner_id") else p.get("owner_id"))
            for p in player_list
        ]
        owner_ids = [oid for oid in owner_ids if oid]
        if owner_ids:
            state_qs = (
                WorldDumpCity.objects.filter(dump=current_dump, owner_id__in=owner_ids)
                .exclude(state="")
                .values("owner_id", "state")
                .distinct()
            )
            vacation_ids = set()
            inactive_ids = set()
            inactive_banned_ids = set()
            for row in state_qs:
                if row["state"] == "vacation":
                    vacation_ids.add(row["owner_id"])
                elif row["state"] == "inactive_banned":
                    inactive_banned_ids.add(row["owner_id"])
                elif row["state"] == "inactive":
                    inactive_ids.add(row["owner_id"])
            ctx["vacation_owner_ids"] = vacation_ids
            ctx["inactive_owner_ids"] = inactive_ids
            ctx["inactive_banned_owner_ids"] = inactive_banned_ids

            # First valid spy target city per player (for "Enviar Espião" button)
            spy_targets_qs = (
                WorldDumpCity.objects.filter(
                    dump=current_dump, owner_id__in=owner_ids, type="city"
                )
                .exclude(game_city_id="")
                .exclude(game_city_id="-1")
                .select_related("island")
                .order_by("owner_id", "island__x", "island__y")
            )
            spy_target_map: dict = {}
            for city in spy_targets_qs:
                if city.owner_id not in spy_target_map:
                    spy_target_map[city.owner_id] = city
            ctx["spy_target_map"] = spy_target_map
        else:
            ctx["vacation_owner_ids"] = set()
            ctx["inactive_owner_ids"] = set()
            ctx["inactive_banned_owner_ids"] = set()
            ctx["spy_target_map"] = {}

        # Base query string (without sort/page) for sort links and pagination links
        qs_parts = []
        if current_dump:
            qs_parts.append(f"dump={current_dump.pk}")
        if base.get("selected_game_account"):
            qs_parts.append(f"ga={base['selected_game_account'].pk}")
        if q:
            qs_parts.append(f"q={q}")
        qs_parts.append(f"limit={limit}")
        ctx["base_qs"] = "&".join(qs_parts)
        return ctx


class WorldPlayerDetailView(WorldIntelBaseView):
    template_name = "worldintel/player_detail.html"
    active_tab = "players"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        base = self._base_context()
        ctx.update(base)
        current_dump = base["selected_dump"]
        if not current_dump:
            raise Http404("Nenhum dump disponível.")

        owner_id = str(self.request.GET.get("owner_id") or "").strip()
        owner_name = str(self.request.GET.get("owner_name") or "").strip()
        if not owner_id and not owner_name:
            raise Http404("Player não informado.")

        cities = WorldDumpCity.objects.filter(dump=current_dump, type="city").select_related("island")
        if owner_id:
            cities = cities.filter(owner_id=owner_id)
        else:
            cities = cities.filter(owner_name=owner_name)
        cities = cities.order_by("island__x", "island__y", "name")
        city_list = list(cities)
        if not city_list:
            raise Http404("Player não encontrado neste dump.")

        first = city_list[0]
        island_ids = []
        seen_islands = set()
        for city in city_list:
            sid = str(city.island.island_id or "").strip()
            if sid and sid not in seen_islands:
                seen_islands.add(sid)
                island_ids.append(sid)

        player_score = WorldDumpPlayer.objects.filter(
            dump=current_dump, owner_id=first.owner_id
        ).first() if first.owner_id else None

        ctx["player"] = {
            "owner_id": first.owner_id,
            "owner_name": first.owner_name,
            "ally_tag": first.ally_tag,
            "city_count": len(city_list),
            "island_count": len(island_ids),
            "fight_count": sum(1 for city in city_list if city.in_fight),
            "vacation_count": sum(1 for city in city_list if city.state == "vacation"),
            "inactive_banned_count": sum(1 for city in city_list if city.state == "inactive_banned"),
            "inactive_count": sum(1 for city in city_list if city.state == "inactive"),
            "score": player_score,
        }
        ctx["cities"] = city_list
        ctx["monitor_url"] = self._monitor_url(current_dump.game_account, island_ids)
        spy_target = next(
            (c for c in city_list if c.game_city_id and c.game_city_id != "-1"),
            None,
        )
        ctx["spy_target"] = spy_target
        # N-174/N-175: the marks of this player
        from .models import PlayerMark

        organization = getattr(self.request, "organization", None)
        server_id = current_dump.game_account.server_id if current_dump.game_account else ""
        marks = {m.kind: m for m in PlayerMark.objects.filter(organization=organization, server_id=server_id,
                                                               owner_name__iexact=first.owner_name)} if organization else {}
        ctx["mark_multi"] = marks.get(PlayerMark.KIND_MULTI)
        ctx["mark_pirate"] = marks.get(PlayerMark.KIND_PIRATE)
        ctx["pirate_accounts"] = list(ctx["mark_pirate"].accounts.values_list("name", flat=True)) if ctx["mark_pirate"] else []
        ctx["mark_friend"] = marks.get(PlayerMark.KIND_FRIEND)
        from .services.marks import friends, is_marked
        ctx["is_friend"] = is_marked(first.owner_id, first.owner_name, friends(organization, server_id))
        from apps.diplomacy.sharing import player_partners
        ctx["ip_sharing_partners"] = player_partners(organization, server_id, first.owner_name) if organization else []
        return ctx


class WorldCityDetailView(WorldIntelBaseView):
    """Detalhe de uma cidade específica do WorldDump + relatórios de espionagem vinculados."""

    template_name = "worldintel/city_detail.html"
    active_tab = "players"

    def get_context_data(self, **kwargs):
        from apps.espionage.models import SpyReport

        ctx = super().get_context_data(**kwargs)
        base = self._base_context()
        ctx.update(base)
        current_dump = base["selected_dump"]

        city_id = str(self.request.GET.get("city_id") or "").strip()
        if not city_id:
            raise Http404("city_id não informado.")
        if not current_dump or not current_dump.game_account_id:
            raise Http404("Mundo não encontrado.")

        city = WorldDumpCity.objects.select_related("island", "dump").filter(
            rows_of(self.request.organization), game_city_id=city_id,
            dump__game_account__server_id=current_dump.game_account.server_id
        ).order_by("-dump__captured_at").first()

        if not city:
            raise Http404("Cidade não encontrada no dump.")

        # Relatórios de espionagem para esta cidade (todos, ordenados por mais recente)
        spy_reports = SpyReport.objects.filter(
            target_city_id=city_id, game_account__account__organization=self.request.organization,
            game_account__server_id=current_dump.game_account.server_id
        ).select_related("game_account", "game_account__account").order_by("-created_at")[:50]

        # Último relatório válido por missão
        from django.utils import timezone
        now = timezone.now()
        latest_by_mission: dict = {}
        from apps.espionage.services.sharing import received

        shared = received(self.request.organization, current_dump.game_account.server_id, target_city_id=city_id)
        for report in sorted([*spy_reports, *shared], key=lambda r: r.created_at, reverse=True):      # N-423
            mid = report.mission_id
            if mid not in latest_by_mission:
                latest_by_mission[mid] = report

        # ── Intel display: dados parseados por missão para renderização ──────
        RESOURCE_DISPLAY = [
            ("wood",    "Madeira",  "game/resources/icon_wood.png"),
            ("wine",    "Vinho",    "game/resources/icon_wine.png"),
            ("marble",  "Mármore",  "game/resources/icon_marble.png"),
            ("crystal", "Cristal",  "game/resources/icon_glass.png"),
            ("sulfur",  "Enxofre",  "game/resources/icon_sulfur.png"),
            ("gold",    "Ouro",     "game/resources/icon_gold.png"),
        ]
        intel_display: dict = {}

        # M5 — recursos do armazém
        m5 = latest_by_mission.get(5)
        if m5 and m5.data_json:
            dj = m5.data_json
            resources = [
                {"key": key, "label": label, "icon": icon, "value": dj[key]}
                for key, label, icon in RESOURCE_DISPLAY
                if dj.get(key) is not None
            ]
            if resources:
                intel_display[5] = {"type": "resources", "resources": resources}

        # M26 — workshop: build unit_name → improvements map para cruzar com tropas
        m26 = latest_by_mission.get(26)
        workshop_map: dict = {}
        if m26 and m26.data_json:
            for imp in (m26.data_json.get("workshop_improvements") or []):
                workshop_map[imp["name"]] = imp
            if workshop_map:
                intel_display[26] = {
                    "type":         "workshop",
                    "improvements": list(workshop_map.values()),
                }

        # M6/M7 — tropas e frotas (com bônus M26 se disponíveis)
        for mid in (6, 7):
            mx = latest_by_mission.get(mid)
            if mx and mx.data_json and mx.data_json.get("troops_data"):
                from apps.espionage.services.garrison import adjusted_garrisons
                data, changes = mx.data_json, ""
                if mid == 6:
                    data, changes = adjusted_garrisons(self.request.organization, current_dump.game_account.server_id,
                                                        {city_id: mx})[city_id]
                sections = []
                for section in data["troops_data"]:
                    units = []
                    for unit in section["units"]:
                        u = dict(unit)
                        imp = workshop_map.get(unit["name"])
                        if imp:
                            u["offensive"] = imp.get("offensive", 0)
                            u["defensive"] = imp.get("defensive", 0)
                        units.append(u)
                    sections.append({
                        "category":      section["category"],
                        "category_type": section.get("category_type", ""),
                        "units":         units,
                    })
                intel_display[mid] = {"type": "troops", "sections": sections, "changes": changes}

        # M3 — pesquisa
        m3 = latest_by_mission.get(3)
        if m3 and m3.data_json:
            research = m3.data_json.get("research") or {}
            if research:
                intel_display[3] = {"type": "research", "research": research}

        # Outros: summary text para missões sem parser dedicado
        for mid, report in latest_by_mission.items():
            if mid not in intel_display and (report.report_text or report.data_json):
                text = report.report_text or ""
                intel_display[mid] = {"type": "summary", "text": text[:300]}

        ctx["city"] = city
        ctx["spy_reports"] = spy_reports
        ctx["latest_by_mission"] = latest_by_mission
        ctx["intel_display"] = intel_display
        ctx["now"] = now

        # URL para criar job de espionagem nesta cidade
        owner_id = city.owner_id or ""
        owner_name = city.owner_name or ""
        # ga_param: usa a GA selecionada ou a do dump para pré-selecionar no form
        ga_obj = base.get("selected_game_account") or (current_dump.game_account if current_dump else None)
        ga_param = f"&ga={ga_obj.pk}" if ga_obj else ""
        ctx["spy_job_url"] = (
            f"/jobs/new/form/?action=15"
            f"{ga_param}"
            f"&input_target_city_id={city.game_city_id}"
            f"&input_target_city_name={city.name}"
            f"&input_target_owner={owner_name}"
            f"&input_target_owner_id={owner_id}"
            f"&input_island_id={city.island.island_id}"
        )
        ctx["raid_job_url"] = (
            f"/jobs/new/form/?action=1008"
            f"{ga_param}"
            f"&input_target_city_id={city.game_city_id}"
            f"&input_island_id={city.island.island_id}"
        )
        from .services.marks import friends, is_marked
        world = current_dump.game_account.server_id if current_dump and current_dump.game_account else ""
        ctx["is_friend"] = is_marked(owner_id, owner_name, friends(getattr(self.request, "organization", None), world))
        # Back to player detail
        ctx["player_url"] = (
            f"/intel/players/detail/?owner_id={owner_id}"
            + (f"&dump={current_dump.pk}" if current_dump else "")
            + (f"&ga={base['selected_game_account'].pk}" if base.get("selected_game_account") else "")
        )
        return ctx


class WorldMapView(WorldIntelBaseView):
    template_name = "worldintel/atlas.html"
    active_tab = "map"

    def _selected_dump(self):
        if self.request.GET.get("dump"):
            return super()._selected_dump()
        qs = WorldDump.objects.select_related("account", "game_account").filter(status="complete")
        selected = self._selected_game_account()
        if selected:
            qs = qs.filter(game_account=selected)
        world = str(self.request.GET.get("world") or "")[:32]
        if world and not selected:            # N-440: a change names its world, not a character
            found = newest(self.request.organization, world,
                           qs.filter(game_account__server_id=world).order_by("-captured_at").first())
            return found if found and found.status == "complete" else None
        return self._or_shared(qs.order_by("-captured_at").first(), selected)

    def get_template_names(self):
        if self.request.GET.get("campaign") == "1":
            return ["worldintel/map.html"]
        return super().get_template_names()

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx.update(self._base_context())
        dump = ctx["selected_dump"]
        query = {"dump": str(dump.pk)} if dump else {}
        if ctx["selected_game_account"]:
            query["ga"] = str(ctx["selected_game_account"].pk)
        ctx["map_query"] = "?" + urlencode(query)
        if dump is None and self.request.GET.get("changes") and self.request.GET.get("world"):
            from .services import changes

            ctx["island_changes"] = changes.recent(self.request.organization, self.request.GET["world"][:32], 7 * changes.DAY)
        return ctx


class WorldIslandListView(WorldMapView):
    active_tab = "islands"


@method_decorator(gzip_page, name="get")
class AtlasDataView(WorldMapView):
    """Never compute campaign history for a normal map or list request."""

    def get(self, request, *args, **kwargs):
        from django.utils.cache import patch_cache_control
        from apps.worldintel.services import atlas

        dump = self._selected_dump()
        if not dump or (request.GET.get("dump") and str(dump.pk) != request.GET["dump"]):
            raise Http404
        if "ids" in request.GET:
            ids = request.GET["ids"].split(",")
            if len(ids) > 40 or not all(re.fullmatch(r"[0-9]{1,18}", pk) for pk in ids):
                return JsonResponse({"error": "Seleção inválida"}, status=400)
            payload = {"cities": atlas.city_rows(dump, ids)}
        elif "changes" in request.GET:
            from apps.worldintel.services import changes

            hours = request.GET["changes"][:4]
            world = dump.game_account.server_id if dump.game_account_id else ""
            payload = {"changes": changes.recent(request.organization, world, int(hours) if hours.isdecimal() else changes.DAY)}
        elif "q" in request.GET:
            payload = {"matches": atlas.find(dump, request.GET["q"])}
        else:
            payload = atlas.index(dump, self._selected_game_account())
        payload["revision"] = dump.updated_at.isoformat()
        response = JsonResponse(payload, json_dumps_params={"separators": (",", ":"), "ensure_ascii": False})
        patch_cache_control(response, private=True, no_store=True)
        return response


class AtlasExcludeOptionsView(WorldMapView):
    """The map's "leave out" suggestions (HTMX): alliances and players with targets in the collection."""

    def get(self, request, *args, **kwargs):
        from django.shortcuts import render
        from apps.worldintel.services import atlas

        dump = self._selected_dump()
        if not dump:
            raise Http404
        options = atlas.exclusion_options(dump, request.GET.get("q", ""))
        return render(request, "worldintel/partials/exclude_options.html", {"options": options,
                                                                           "q": request.GET.get("q", "").strip()})


class WorldMapDataView(WorldMapView):
    """The summary the map draws, as JSON (kept for a few minutes)."""

    def get(self, request, *args, **kwargs):
        from .services.world_map import current_campaign_root, map_summary

        dump = self._selected_dump()
        if dump is None:
            return JsonResponse({"islands": []})
        selected = self._selected_game_account()
        if selected:
            root = current_campaign_root(selected)
        else:
            # "Todos": the organization's newest campaign in this world, whoever runs it
            root = current_campaign_root(server_id=dump.game_account.server_id if dump.game_account_id else None,
                                         organization_id=dump.account.organization_id)
        summary = map_summary(dump, root, history=request.GET.get("summary") != "1")
        if root is not None and root.game_account_id:
            summary = {**summary, "runner": root.game_account.name if root.game_account else ""}
        return JsonResponse(summary)


class WorldMapIslandView(WorldIntelBaseView):
    def get_template_names(self):
        if self.request.GET.get("report") == "1":
            return ["worldintel/partials/island_report.html"]
        return ["worldintel/partials/map_island.html"]

    def get_context_data(self, **kwargs):
        from .services.world_map import island_detail

        ctx = super().get_context_data(**kwargs)
        dump = self._selected_dump()
        detail = island_detail(dump, str(self.request.GET.get("island") or "")) if dump else None
        if detail is None:
            raise Http404
        ctx.update(detail)
        ctx["selected_dump"] = dump
        ctx["islands_url"] = (reverse("worldintel:islands") + "?" +
                              urlencode({"dump": str(dump.pk), "q": f"{detail['island'].x}:{detail['island'].y}"}))
        ctx["monitor_url"] = self._monitor_url(dump.game_account, [str(detail["island"].island_id)])
        return ctx


class WorldMapSearchView(WorldIntelBaseView):
    def get(self, request, *args, **kwargs):
        from .services.world_map import search_islands

        dump = self._selected_dump()
        return JsonResponse({"islands": search_islands(dump, str(request.GET.get("q") or "")) if dump else []})


class PlayerMarkToggleView(WorldIntelBaseView):
    """N-174/N-175: mark a player as a possible multi account or as a piracy target (again: unmark)."""

    def post(self, request, *args, **kwargs):
        from django.utils.http import url_has_allowed_host_and_scheme

        from .models import PlayerMark
        from .services.marks import toggle

        dump = self._selected_dump_from(request.POST)
        kind = str(request.POST.get("kind") or "")
        owner_name = str(request.POST.get("owner_name") or "").strip()
        organization = getattr(request, "organization", None)
        if dump is None or not dump.game_account or kind not in (PlayerMark.KIND_MULTI, PlayerMark.KIND_PIRATE, PlayerMark.KIND_FRIEND) or not owner_name or organization is None:
            raise Http404
        toggle(organization, dump.game_account.server_id, kind, owner_id=str(request.POST.get("owner_id") or ""),
               owner_name=owner_name, user=request.user.get_username(),
               main_owner_name=str(request.POST.get("main_owner_name") or ""), note=str(request.POST.get("note") or ""))
        if kind == PlayerMark.KIND_FRIEND:
            targets_changed(organization)
        back = str(request.POST.get("next") or "")
        if not url_has_allowed_host_and_scheme(back, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
            back = reverse("worldintel:players")
        return HttpResponseRedirect(back)

    def _selected_dump_from(self, data):
        dump_id = str(data.get("dump") or "").strip()
        return (WorldDump.objects.select_related("game_account").filter(pk=dump_id).first()
                or shared_map(self.request.organization, dump_id)) if dump_id else None


class PirateTargetAccountsView(WorldIntelBaseView):
    """N-469: which accounts go for a player marked as a piracy target (none: any of them) and the rules of its own (the
    empty ones follow each account). Answers with its card."""

    def post(self, request, pk):
        from apps.accounts.models import GameAccount
        from apps.piracy.hunt import own_rules
        from apps.piracy.marked import cards

        from .models import PlayerMark

        organization = getattr(request, "organization", None)
        mark = get_object_or_404(PlayerMark.objects, pk=pk, organization=organization, kind=PlayerMark.KIND_PIRATE) if organization else None
        if mark is None:
            raise Http404
        asked = {str(value) for value in request.POST.getlist("account") if value}
        found = [ga for ga in GameAccount._base_manager.filter(account__organization=organization, server_id=mark.server_id) if str(ga.pk) in asked]
        if len(found) != len(asked):                                 # never falls back to "any account" by mistake
            raise Http404
        mark.accounts.set(found)
        mark.rules = own_rules(request.POST)
        mark.note = " ".join(str(request.POST.get("note", mark.note)).split())[:255]
        mark.save(update_fields=["rules", "note", "updated_at"])
        card = next(iter(cards(organization, mark.server_id, only=mark.pk)), None)
        if card is None:
            raise Http404
        return render(request, "worldintel/partials/pirate_marked_card.html", {"c": card, "dump_id": str(request.POST.get("dump") or "")[:36]})


class RaidQueueView(WorldIntelBaseView):
    def post(self, request, pk):
        import json
        from django.contrib import messages
        from django.db import transaction
        from apps.jobs.models import Job
        org = getattr(request, "organization", None)
        if not org:
            raise Http404
        server = request.POST.get("server_id", "")
        city = request.POST.get("city_id", "")
        action = request.POST.get("action")
        allowed = self._game_accounts().filter(account__organization=org, server_id=server)
        if action in ("restart", "close"):                       # N-473: a queue whose raid ended in an error
            from .services import raid_resume
            get_object_or_404(Job.objects, pk=pk, action_code=1008, account__organization=org, game_account__in=allowed)
            refused = raid_resume.resume(pk) if action == "restart" else raid_resume.close(pk)
            if refused:
                messages.warning(request, refused)
            return self._back(request, org, server)
        with transaction.atomic():
            if action == "adopt":
                candidate = get_object_or_404(Job.objects.only("game_account_id"), pk=pk, action_code=1008,
                                              game_account__in=allowed)
                get_object_or_404(allowed.select_related(None).select_for_update(), pk=candidate.game_account_id)
            job = get_object_or_404(Job.objects.select_for_update(), pk=pk, action_code=1008,
                                    account__organization=org, game_account__in=allowed)
            data = json.loads(job.inputs_json)
            if not data.get("raid_position") and action != "adopt":
                raise Http404
            moving = action in ("up", "down", "next", "move")
            if data.get("_queue_successor") or (job.status not in ("scheduled", "queued") and
                                                 not (moving and job.status == "running")):
                messages.warning(request, "A fila mudou ou está executando. Confira a etapa atual e tente novamente.")
            else:
                if action == "adopt":
                    from apps.accounts.services.agent_versions import parse_version
                    from apps.jobs.services.raid_ships import ACTIVE
                    from .services.raid_queue import attach_head
                    if not city or city != str(data.get("target_city_id")) or data.get("raid_position"):
                        raise Http404
                    if (parse_version(job.node.agent_version) or ()) < (0, 10, 0):
                        messages.warning(request, "Atualize o agente para usar a fila.")
                    elif Job.objects.filter(game_account_id=job.game_account_id, action_code=1008,
                            status__in=ACTIVE, inputs_json__contains='"raid_position"').exists():
                        messages.warning(request, "Já existe uma fila para esse personagem.")
                    else:
                        attach_head(data)
                elif moving or action == "remove":
                    from .services.raid_queue import edit_pending
                    if not edit_pending(job, data, city, action, request.POST.get("to")):
                        messages.warning(request, "A posição mudou. Confira a fila atual.")
                elif city == str(data["target_city_id"]) and action in ("pause", "resume", "skip"):
                    if action == "skip":
                        data["raid_skip"] = True
                    else:
                        data["raid_paused"] = action == "pause"
                else:
                    raise Http404
                job.inputs_json = json.dumps(data)
                job.save(update_fields=["inputs_json"])
        return self._back(request, org, server)

    @staticmethod
    def _back(request, org, server):
        from time import time_ns
        from django.core.cache import cache
        from django.http import QueryDict

        cache.set(_targets_version_key(org), time_ns(), 24 * 3600)
        query = QueryDict(request.POST.get("back", ""), mutable=True)
        query["view"] = "raid"
        query["server_id"] = server
        return HttpResponseRedirect(reverse("worldintel:targets") + "?" + query.urlencode())


class TargetIgnoreView(WorldIntelBaseView):
    """Only accept a current stock report or an existing rule in this world."""
    def post(self, request):
        from time import time_ns
        from django.core.cache import cache
        from django.http import QueryDict
        from .models import PlayerMark
        from .services.targets import raid_targets

        org = getattr(request, "organization", None)
        server = request.POST.get("server_id", "")
        if not org or not server or not self._game_accounts().filter(account__organization=org, server_id=server).exists():
            raise Http404
        kinds = (PlayerMark.KIND_IGNORE_PLAYER, PlayerMark.KIND_IGNORE_TAG, PlayerMark.KIND_IGNORE_CITY)
        rules = PlayerMark.objects.filter(organization=org, server_id=server)
        if request.POST.get("alert"):
            from apps.espionage.models import RaidAlertSent
            RaidAlertSent.objects.filter(pk=request.POST["alert"], game_account__server_id=server,
                                         game_account__account__organization=org,
                                         ignored_report_id=request.POST.get("report", "")).update(ignored_report_id="")
        elif request.POST.get("remove"):
            rules.filter(kind__in=kinds, pk=request.POST["remove"]).delete()
        else:
            kind = request.POST.get("kind")
            if kind not in kinds:
                raise Http404
            rows = raid_targets(org, server, min_total=0, city_ids=[request.POST.get("city_id", "")])["targets"]
            if len(rows) != 1:
                raise Http404
            row = rows[0]
            key, name, description = {
                PlayerMark.KIND_IGNORE_CITY: (row["city_id"], row["city_id"], row["name"] or row["city_id"]),
                PlayerMark.KIND_IGNORE_PLAYER: (row["owner_id"] or "", row["owner"], ""),
                PlayerMark.KIND_IGNORE_TAG: ("", row["ally"], ""),
            }[kind]
            if not name.strip() or name != request.POST.get("name"):
                raise Http404
            rules.get_or_create(organization=org, server_id=server, kind=kind, owner_name=name.strip(),
                                defaults={"owner_id": key, "note": description, "created_by": request.user.get_username()})
        cache.set(_targets_version_key(org), time_ns(), 24 * 3600)
        query = QueryDict(request.POST.get("back", ""), mutable=True)
        query["view"] = "raid"
        return HttpResponseRedirect(reverse("worldintel:targets") + "?" + query.urlencode())


class WorldTargetsView(WorldIntelBaseView):
    """N-174: Inteligência > Alvos — rich targets to raid, piracy targets and possible multi accounts."""

    template_name = "worldintel/targets.html"
    active_tab = "targets"
    VIEWS = ("raid", "pirate", "multi")

    def get_template_names(self):
        # the filters and the pages swap only the list
        if self.request.headers.get("HX-Target") == "tg-list":
            return ["worldintel/partials/targets_raid.html"]
        if self.request.headers.get("HX-Target") == "tgWhoList":
            return ["worldintel/partials/targets_who_options.html"]
        return [self.template_name]

    def render_to_response(self, context, **kwargs):
        if self.request.headers.get("HX-Target") == "tgWhoList":
            context = {**context, "options": getattr(self, "_who_options", {"tags": [], "players": [], "cities": []}),
                       "q": self.request.GET.get("q", "").strip()}
        return super().render_to_response(context, **kwargs)

    def get_context_data(self, **kwargs):
        from django.core.cache import cache

        from apps.espionage.services.validity import setting

        from .models import PlayerMark
        from .services.marks import marks_of, suggestions
        from .services.targets import RESOURCES, piracy_overview, raid_targets

        ctx = super().get_context_data(**kwargs)
        ctx.update(self._base_context())
        dump = ctx["selected_dump"]
        view = self.request.GET.get("view") if self.request.GET.get("view") in self.VIEWS else "raid"
        organization = getattr(self.request, "organization", None)
        server_id = dump.game_account.server_id if dump and dump.game_account else ""
        ctx.update({"view": view, "resources": RESOURCES, "server_id": server_id})
        if not dump:
            return ctx
        if view == "raid":
            try:
                min_total = max(0, int(self.request.GET.get("min") or setting("spy_rich_threshold")))
            except ValueError:
                min_total = setting("spy_rich_threshold")
            from .services.targets import SORT_LAYERS, SORTS, sort_layers, sort_targets
            layers = sort_layers(self.request.GET.get("res") or "", self.request.GET.get("dir") or "")
            undefended = self.request.GET.get("undefended") == "1"
            try:
                tmax = int(self.request.GET.get("tmax") or 0)
            except ValueError:
                tmax = 0
            from .services.targets import TABS, tab_of
            tab = self.request.GET.get("tab") or ("ignored" if self.request.GET.get("ignored") == "1" else "open")
            tab = tab if tab in [key for key, _label, _icon in TABS] else "open"
            only_ignored = tab == "ignored"
            from .services.raid_queue import queue_jobs, queue_panel, queue_totals
            from .services.raid_resume import stopped
            ctx["raid_queues"] = queue_panel(queue_jobs(organization, server_id).order_by("-created_at"), stopped(organization, server_id))
            ctx["raid_totals"] = queue_totals(ctx["raid_queues"])
            ctx["raids_going"] = sum(not q["stopped"] for q in ctx["raid_queues"])
            hide_raided = self.request.GET.get("hide_raided") == "1"
            # N-382: a raid sent from here renews the list (the version goes up), so it shows as raided at once
            version = cache.get(_targets_version_key(organization)) or 0
            key = (f"targets_raid475:{getattr(organization, 'pk', '-')}:{version}:{server_id}:{min_total}::"
                   f"{int(undefended)}")
            found = cache.get(key)
            if found is None:
                found = raid_targets(organization, server_id, min_total=min_total, only_undefended=undefended, tabs=True)
                cache.set(key, found, 5 * 60)
            # N-420: what is being raided stays under "Em saque" whatever the filters; the search looks in every tab
            targets = [t for t in found["targets"] if tab_of(t) == "raiding" or (
                       (not tmax or (t["trip"] and t["trip"] <= tmax * 3600)) and not (hide_raided and t["state"] == "raided"))]
            # search by city, player or alliance (chips): only their targets
            from .services.targets import target_matches, target_who_options
            who = [w for w in self.request.GET.getlist("who") if w.partition(":")[0] in ("tag", "player", "city")][:10]
            if self.request.headers.get("HX-Target") == "tgWhoList":
                self._who_options = target_who_options([{**t, "tab": tab_of(t)} for t in targets], self.request.GET.get("q", ""))
            owners = {str(t.get("owner_id") or t.get("owner") or ""): t.get("owner") for t in found["targets"]}
            towns = {t["city_id"]: t["name"] for t in found["targets"]}
            ctx["who_chips"] = [{"value": w, "kind": w.partition(":")[0], "label": f"[{w[4:]}]" if w.startswith("tag:") else
                                 (towns.get(w[5:]) or w[5:]) if w.startswith("city:") else (owners.get(w[7:]) or w[7:])}
                                for w in who]
            targets = [t for t in targets if target_matches(t, who)]
            placed = [tab_of(t) for t in targets]
            ctx["tabs"] = [{"key": key, "label": label, "icon": icon, "count": placed.count(key)} for key, label, icon in TABS]
            targets = sort_targets([t for t, place in zip(targets, placed) if place == tab], layers)
            query = self.request.GET.copy()
            query.pop("page", None)
            query.pop("q", None)
            page_obj = Paginator(targets, 60).get_page(self.request.GET.get("page"))
            back = self.request.GET.copy()
            back.pop("q", None)
            ctx["ignore_rules"] = only_ignored and PlayerMark.objects.filter(
                organization=organization, server_id=server_id,
                kind__in=(PlayerMark.KIND_IGNORE_PLAYER, PlayerMark.KIND_IGNORE_TAG, PlayerMark.KIND_IGNORE_CITY))
            ctx.update({"targets": list(page_obj.object_list), "page_obj": page_obj, "qs": query.urlencode(),
                        "min_total": min_total, "res": ",".join(key for key, _reverse in layers),
                        "dir": ",".join("rev" if reverse else "" for _key, reverse in layers), "sorts": SORTS,
                        "layers": [{"key": key, "reverse": reverse} for key, reverse in layers],
                        "more_layers": len(layers) < SORT_LAYERS, "undefended": undefended, "tmax": tmax,
                        "tab": tab, "only_ignored": only_ignored, "hide_raided": hide_raided, "back": back.urlencode(),
                        "trip_options": (1, 2, 3, 4, 6, 8, 12, 24)})
        elif view == "pirate":
            from apps.piracy.balance import balance
            from apps.piracy.hunt import panel
            from apps.piracy.marked import cards
            from apps.piracy.ranking import board
            ctx["piracy"] = piracy_overview(organization, server_id)
            ctx["piracy"]["rank"] = board(organization, server_id, dump, self.request.GET.get("day") or "")
            ctx["piracy"]["marked"] = cards(organization, server_id)
            ctx["piracy"]["hunt"] = panel(organization, server_id, ctx["piracy"]["rank"], dump)
            ctx["piracy"]["balance"] = balance(organization, server_id, (ctx["piracy"]["rank"] or {}).get("ends"), self.request.GET.get("round") or "")
        else:
            ctx["multi_marks"] = list(marks_of(organization, server_id, PlayerMark.KIND_MULTI))
            ctx["suggestions"] = suggestions(dump, organization)
        return ctx


def _targets_version_key(organization) -> str:
    return f"targets_raid_ver:{getattr(organization, 'pk', '-')}"


def targets_changed(organization) -> None:
    """The kept list of targets no longer holds: the next page builds it again."""
    from time import time_ns

    from django.core.cache import cache

    cache.set(_targets_version_key(organization), time_ns(), 24 * 3600)


class WorldTargetRaidView(WorldIntelBaseView):
    """N-174: "Roubar" from the targets page — the same raid job the Telegram button creates, from the best account.
    N-382: one target or many at once (target = "city:island:owner id"), with the accounts
    chosen and each one's city (empty = its city nearest to each target); back to the page with the same filters."""

    preview = False

    def post(self, request, *args, **kwargs):
        from time import time_ns

        from django.contrib import messages
        from django.core.cache import cache
        from django.http import QueryDict

        from apps.espionage.api.views import _choose_raid_account, _parse_enemy_intel
        from apps.telegram.api.webhook import _create_raid_job
        from .services.targets import raid_targets

        organization = getattr(request, "organization", None)
        server_id = request.POST.get("server_id", "").strip()
        back = QueryDict(request.POST.get("back", ""), mutable=True)
        back.pop("q", None)
        back["view"] = "raid"
        done_url = reverse("worldintel:targets") + "?" + back.urlencode()

        # Also block boosted POSTs from tabs still running the pre-fix UI.
        if not self.preview and "target" in request.POST and (request.POST.get("bulk_confirmed") != "1"
                                         or request.headers.get("HX-Request") == "true"):
            messages.error(request, "Lote sem confirmação. Atualize a página e revise os saques novamente.")
            return HttpResponseRedirect(done_url)

        requested = {}
        # "pending": targets still without an account in the review; a confirmation leaves them out.
        values = request.POST.getlist("target") + (request.POST.getlist("pending") if self.preview else []) or [
            f"{request.POST.get('city_id', '')}:{request.POST.get('island_id', '')}:{request.POST.get('owner_id', '')}"
        ]
        if not server_id or len(values) > 60:
            raise Http404
        for raw in values:
            city, _, rest = raw.partition(":")
            island, _, owner_id = rest.partition(":")
            if not city.isdigit() or not island.isdigit():
                raise Http404
            requested[city] = (island, owner_id)

        defaults = {}
        for value in request.POST.getlist("pick"):
            ga_id, _, city = value.partition(":")
            defaults[ga_id] = city or request.POST.get(f"src_{ga_id}", "")

        # Re-read the selected reports rather than trusting cached cards or submitted origins.
        # Only the explicit expired tab can opt into reviewing historical stock.
        expired_tab = back.get("tab") == "expired"
        current = raid_targets(organization, server_id, min_total=0, city_ids=list(requested), expired=expired_tab)
        targets = {t["city_id"]: t for t in current["targets"]}
        from .services.raid_review import RaidReview
        mode = request.POST.get("raid_mode", "parallel")
        if mode not in ("parallel", "queue", "next"):
            raise Http404
        sequential = mode in ("queue", "next")
        plan = RaidReview({a["ga_id"] for t in targets.values() for a in t["accounts"]}, sequential=sequential)
        created, failed, unassigned = [], [], []
        for city, (island, owner_id) in requested.items():
            target = targets.get(city)
            if (not target or target["multi"] or target["ignore_reasons"] or target["state"] == "raiding"
                    or str(target["island_id"]) != island or str(target["owner_id"] or "") != owner_id):
                failed.append(f"Alvo {city} indisponível ou já em saque.")
                continue
            if target["vacation"]:
                failed.append(f"{target['name'] or city} — {target['owner']} está de férias.")
                continue
            if target.get("expired"):
                # Bind the confirmation to the actual reading shown in the review, including shared readings.
                target["review_stamp"] = target["read_at"].isoformat() + "/" + target["expires_at"].isoformat()
                if not self.preview and (
                    not expired_tab or "target" not in request.POST
                    or request.POST.get(f"expired_{city}") != target["review_stamp"]
                ):
                    failed.append(f"Alvo {city} com leitura vencida. Revise o saque novamente.")
                    continue
            # An explicit selection on this card replaces the shared origins for this target only.
            picks = {}
            for value in request.POST.getlist(f"origin_{city}"):
                ga_id, _, src = value.partition(":")
                if ga_id:
                    picks[ga_id] = src
            picks = picks or defaults
            if picks:
                accounts = {a["ga_id"]: a for a in target["accounts"]}
                for ga_id, src in picks.items():
                    account = accounts.get(ga_id)
                    if not account or (src and src not in {c["city_id"] for c in account["cities"]}):
                        failed.append(f"{target['name']} — conta ou cidade de origem indisponível.")
                        continue
                    valid = plan.add(target, account, src or account["city_id"])
                    if self.preview or sequential:
                        continue
                    if not valid:
                        failed.append(f"{target['name']} — " + ", ".join(plan.rows[-1]["missing"]))
                        continue
                    ok, msg = _create_raid_job(city, island, ga_id, source_city_id=src or account["city_id"])
                    (created if ok else failed).append(msg if ok else f"{target['name']} — {msg}")
                continue
            owner = target["owner"]
            intel = _parse_enemy_intel(city, owner_id, server_id, owner, organization=organization)
            choices = _choose_raid_account(city, owner_id, server_id, top_n=1, enemy_intel=intel)
            if not choices and self.preview:
                unassigned.append({"target": target, "reason": "Nenhuma conta vence agora, ou todas sem mercantes"})
                continue
            if not choices:
                failed.append(f"Nenhuma conta vence {owner or 'o alvo'} [{city}] agora (ou todas sem mercantes).")
                continue
            top = choices[0]
            account = next((a for a in target["accounts"] if a["ga_id"] == str(top["ga_id"])), None)
            if not account:
                failed.append(f"{target['name']} — origem indisponível.")
                continue
            valid = plan.add(target, account, str(top["source_city_id"]))
            if self.preview or sequential:
                continue
            if not valid:
                failed.append(f"{target['name']} — " + ", ".join(plan.rows[-1]["missing"]))
                continue
            ok, msg = _create_raid_job(city, island, str(top["ga_id"]), source_city_id=str(top["source_city_id"]))
            (created if ok else failed).append(f"{top['source_city_name']} ({top['ga_name']})" if ok else msg)
        if sequential:
            from .services.raid_queue import queue_errors, start_queues
            failed.extend(queue_errors(plan.rows, organization, insert_next=mode == "next"))
            if not self.preview and not failed and plan.rows:
                created, failed = start_queues(plan.rows, organization, insert_next=mode == "next")
        if self.preview:
            from django.shortcuts import render

            from .services.raid_review import origin_choices
            return render(request, "worldintel/partials/raid_review.html", {
                "unassigned": unassigned, "shared": origin_choices(plan.rows, unassigned),
                "rows": plan.rows, "failed": failed, "blocked": plan.blocked or not plan.rows or (sequential and failed),
                "sequential": sequential, "insert_next": mode == "next", "multiple": len(requested) > 1,
                "server": server_id, "back": back.urlencode(),
            })
        if created or failed:
            cache.set(_targets_version_key(organization), time_ns(), 24 * 3600)
        if created:
            if sequential:
                messages.success(request, f"Fila confirmada para {len(created)} personagem(ns). {len(plan.rows)} saques.")
            elif len(created) == 1 and len(requested) == 1 and not picks:
                messages.success(request, f"Saque criado em {created[0]}.")
            else:
                messages.success(request, "1 saque criado." if len(created) == 1 else f"{len(created)} saques criados.")
        if failed:
            messages.error(request, ("1 pedido sem envio. " if len(failed) == 1 else f"{len(failed)} pedidos sem envio. ") + " · ".join(failed[:3]))
        return HttpResponseRedirect(done_url)
