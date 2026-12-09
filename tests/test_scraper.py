# -*- coding: utf-8 -*-
import json
from datetime import datetime, timedelta

from app import dedup, scraper
from app.models import Listing, PriceHistory, ScrapeRun
from app.sources.olx import Olx
from app.sources.otodom import Otodom, extract_next_data, find_search_block


def _load(fixtures):
    html = '<script id="__NEXT_DATA__">%s</script>' % (fixtures / "otodom_search.json").read_text(encoding="utf-8")
    items, _ = find_search_block(extract_next_data(html))
    oto = [Otodom().parse_item(it, "sale") for it in items]
    olx = [Olx().parse_item(it, "sale") for it in json.loads((fixtures / "olx_offers.json").read_text(encoding="utf-8"))["data"]]
    return oto, olx


def test_upsert_history_removal_dedup(clean_db, fixtures):
    db = clean_db
    oto, olx = _load(fixtures)
    run = ScrapeRun(kind="sale", status="running")
    db.add(run)
    db.commit()
    now = datetime.utcnow()
    unknown = {}
    for raw in oto + olx:
        scraper.upsert(db, raw, run, now, unknown)
    db.commit()
    assert run.new == 4 and db.query(Listing).count() == 4
    # повторный обход: цена изменилась -> история, статус new не растёт
    oto[0].price = 760000
    scraper.upsert(db, oto[0], run, now + timedelta(hours=1), unknown)
    db.commit()
    l = db.query(Listing).filter_by(source="otodom", source_id="65432101").one()
    assert l.price_pln == 760000
    assert db.query(PriceHistory).filter_by(listing_id=l.id).count() == 2
    assert run.price_changes == 1 and run.new == 4
    # ручная правка не перетирается
    l.condition_override = "to_renovate"
    db.commit()
    scraper.upsert(db, oto[0], run, now + timedelta(hours=2), unknown)
    db.commit()
    assert db.get(Listing, l.id).condition_override == "to_renovate"
    # снятие: не видели 4 дня при полном обходе
    old = db.query(Listing).filter_by(source="olx", source_id="900000001").one()
    old.last_seen = now - timedelta(days=4)
    db.commit()
    assert scraper.mark_removed(db, "sale", "olx", now) == 1
    assert db.get(Listing, old.id).is_active is False
    # дубли: зеркало OLX -> Otodom по external_url, представитель — дешевле
    stats = dedup.rebuild_groups(db)
    assert stats["mirror"] == 1
    mirror = db.query(Listing).filter_by(source="olx", source_id="900000002").one()
    assert mirror.dedup_group == l.dedup_group and mirror.group_size == 2
    assert l.is_representative is True and mirror.is_representative is False   # 760k < 780k
    # «інша квартира»
    dedup.detach(db, mirror.id)
    assert db.get(Listing, mirror.id).group_size == 1 and db.get(Listing, l.id).group_size == 1


def test_shared_render_does_not_merge_different_flats(clean_db):
    """У квартир застройщика первая картинка — общий рендер дома. Ключ «только
    картинка» на первом прогоне прятал 31.7% каталога (группы до 44 разных квартир)."""
    db = clean_db
    img = "https://ireland.apollo.olxcdn.com/v1/files/render-of-the-building/image;s=1280x1024"

    def flat(sid, rooms, area, floor, price):
        return Listing(source="otodom", source_id=sid, offer_type="sale", url="https://x/%s" % sid,
                       rooms=rooms, area=area, floor=floor, price_pln=price, osiedle=u"Żerniki",
                       first_image=img, is_active=True)

    a, b, c, d = flat("1", 2, 35.2, 1, 423524), flat("2", 3, 68.0, 11, 1051343), \
        flat("3", 2, 35.2, 1, 470000), flat("4", 2, 35.2, 5, 430000)
    db.add_all([a, b, c, d])
    db.commit()
    stats = dedup.rebuild_groups(db)
    for x in (a, b, c, d):
        db.refresh(x)
    assert a.dedup_group == c.dedup_group and a.group_size == 2      # тот же лот подан дважды (цена врозь на 11%)
    assert stats["image"] == 1 and stats["numeric"] == 0
    assert b.group_size == 1 and d.group_size == 1                  # другой метраж / другой этаж — другие квартиры
    assert a.is_representative and not c.is_representative          # представитель — дешевле


def test_run_scrape_returns_id_and_reports_skipped(clean_db, fixtures, monkeypatch):
    """Прогон целиком на подставном источнике. Раньше `return run.id` после закрытия
    сессии падал с DetachedInstanceError, и каждый прогон — даже успешный —
    заканчивался в server.log строкой «прогон sale упал»."""
    db = clean_db
    oto, _ = _load(fixtures)

    class FakeSource(Otodom):
        name = "otodom"
        needs_details = False

        def iter_pages(self, offer_type, fetcher, start_page=1, settings=None):
            self.skipped["outside"] = 2
            yield 1, 1, oto

    class FakeFetcher:
        stats = {"requests": 1, "retries": 0, "blocked": 0, "browser": 0}

        def close(self):
            pass

    monkeypatch.setattr(scraper, "REGISTRY", {"otodom": FakeSource})
    monkeypatch.setattr(scraper, "get_source", lambda name: FakeSource())
    monkeypatch.setattr(scraper, "make_fetcher", lambda settings, stop_check=None, dump=False: FakeFetcher())
    calls = []

    def fake_post(db, run=None, kind="sale", with_translate=True):
        calls.append(("post", with_translate, scraper.is_running()))
        return u"пересчёты пропущены"

    monkeypatch.setattr(scraper, "post_process", fake_post)
    monkeypatch.setattr(scraper, "translate_after_run", lambda: calls.append(("translate", scraper.is_running())))
    run_id = scraper.run_scrape("sale", "otodom")
    run = db.get(ScrapeRun, run_id)
    assert run.status == "done" and run.full is True and run.seen == 2 and run.new == 2
    assert u"otodom: не взято — вне Вроцлава 2" in run.message
    assert scraper.is_running() is False
    # перевод — не шаг прогона: пересчёты идут без него, а очередь стартует, когда прогон
    # уже закрыт (иначе часы перевода на общей видеокарте держали бы 409 для триггеров)
    assert calls == [("post", False, True), ("translate", False)]


def test_run_without_network_is_failed_not_done(clean_db, monkeypatch):
    """29.10–01.11.2026 ПК был без сети: 11 прогонов не собрали ни одного объявления,
    а в базе легли как «done, ошибок 0» — прибавку к run.errors стирал db.rollback()."""
    db = clean_db

    class DeadSource:
        name = "otodom"
        skipped = {}
        needs_details = False

        def iter_pages(self, offer_type, fetcher, start_page=1, settings=None):
            raise OSError("[WinError 10060] A connection attempt failed")
            yield  # noqa: unreachable — делает функцию генератором

    class FakeFetcher:
        stats = {"requests": 1, "retries": 0, "blocked": 0, "browser": 0}

        def close(self):
            pass

    monkeypatch.setattr(scraper, "REGISTRY", {"otodom": DeadSource, "olx": DeadSource})
    monkeypatch.setattr(scraper, "get_source", lambda name: DeadSource())
    monkeypatch.setattr(scraper, "make_fetcher", lambda settings, stop_check=None, dump=False: FakeFetcher())
    monkeypatch.setattr(scraper, "post_process", lambda db, run=None, kind="sale", with_translate=True: u"")
    monkeypatch.setattr(scraper, "translate_after_run", lambda: None)
    run = db.get(ScrapeRun, scraper.run_scrape("sale", "all"))
    assert run.status == "failed" and run.errors == 2 and not run.full
    assert "WinError 10060" in run.message


def test_unrecognized_listing_page_removes_nothing(clean_db, monkeypatch):
    """F-012 Codex 03.11.2026: страница с __NEXT_DATA__, но без searchAds, проходила как
    пустая полная выдача — прогон «done, full», и всё старше 3 дней снималось."""
    db = clean_db
    old = datetime.utcnow() - timedelta(days=5)
    db.add_all([Listing(source="otodom", source_id=str(i), offer_type="sale", url="https://x/%d" % i,
                        title_pl="a", is_active=True, last_seen=old, first_seen=old) for i in range(25)])
    db.commit()
    html = '<script id="__NEXT_DATA__" type="application/json">{"props":{"pageProps":{"data":{}}}}</script>'

    class FakeFetcher:
        stats = {"requests": 1, "retries": 0, "blocked": 0, "browser": 0}

        def get_html(self, url, params=None):
            return html

        def dump(self, *a):
            pass

        def close(self):
            pass

    class Src(Otodom):
        needs_details = False

    class Empty(Src):                     # ответ «понят», но объявлений ноль (OLX без metadata)
        def iter_pages(self, offer_type, fetcher, start_page=1, settings=None):
            yield 1, 1, []

    monkeypatch.setattr(scraper, "make_fetcher", lambda settings, stop_check=None, dump=False: FakeFetcher())
    monkeypatch.setattr(scraper, "post_process", lambda db, run=None, kind="sale", with_translate=True: u"")
    monkeypatch.setattr(scraper, "translate_after_run", lambda: None)
    for cls, said in ((Src, "searchAds"), (Empty, u"выдача пуста при 25 активных")):
        monkeypatch.setattr(scraper, "REGISTRY", {"otodom": cls})
        monkeypatch.setattr(scraper, "get_source", lambda name, cls=cls: cls())
        run = db.get(ScrapeRun, scraper.run_scrape("sale", "otodom"))
        assert run.status == "failed" and run.removed == 0 and not run.full, run.message
        assert said in run.message
        assert db.query(Listing).filter(Listing.is_active.is_(True)).count() == 25


def test_small_catalog_unknown_answer_is_a_failure_honest_empty_is_not(clean_db, monkeypatch):
    """F-012 Codex 06.11.2026: порог ≥20 активных не спасает малый каталог, если непонятый
    ответ выглядит пустым: {"metadata":{}} у OLX и пустой searchAds у Otodom снимали все 19.
    Честная пустая выдача при этом должна снимать: объявлений и правда нет."""
    db = clean_db
    old = datetime.utcnow() - timedelta(days=5)

    def seed(source):
        db.query(Listing).delete()
        db.add_all([Listing(source=source, source_id=str(i), offer_type="sale", url="https://x/%d" % i,
                            title_pl="a", is_active=True, last_seen=old, first_seen=old) for i in range(19)])
        db.commit()

    class FakeFetcher:
        stats = {"requests": 1, "retries": 0, "blocked": 0, "browser": 0}

        def __init__(self, answer):
            self.answer = answer

        def get_json(self, url, params=None):
            return self.answer

        def get_html(self, url, params=None):
            return '<script id="__NEXT_DATA__" type="application/json">%s</script>' % json.dumps(self.answer)

        def dump(self, *a):
            pass

        def close(self):
            pass

    class Oto(Otodom):
        needs_details = False

    def page(ads):
        return {"props": {"pageProps": {"data": {"searchAds": ads}}}}

    monkeypatch.setattr(scraper, "post_process", lambda db, run=None, kind="sale", with_translate=True: u"")
    monkeypatch.setattr(scraper, "translate_after_run", lambda: None)
    for source, cls, answer, removed in (
            ("olx", Olx, {"metadata": {}}, 0),
            ("olx", Olx, {"data": [], "metadata": {"total_elements": 0}}, 19),
            ("otodom", Oto, page({}), 0),
            ("otodom", Oto, page({"items": [], "pagination": {"totalPages": 0}}), 19)):
        seed(source)
        monkeypatch.setattr(scraper, "REGISTRY", {source: cls})
        monkeypatch.setattr(scraper, "get_source", lambda name, cls=cls: cls())
        monkeypatch.setattr(scraper, "make_fetcher",
                            lambda settings, stop_check=None, dump=False, answer=answer: FakeFetcher(answer))
        run = db.get(ScrapeRun, scraper.run_scrape("sale", source))
        db.expire_all()
        assert run.removed == removed, (source, answer, run.message)
        assert run.status == ("done" if removed else "failed") and bool(run.full) == bool(removed)


def test_unknown_second_page_marks_source_incomplete(clean_db, monkeypatch):
    """F-012 Codex 18.11.2026: первая страница нормальная, вторая — объект вместо списка items. list() делал
    из объекта список ключей, страница «читалась», обход считался полным, и снимались 24 из 25 и 99 из 100.
    Порог «20 активных» защищает только целиком пустой обход."""
    db = clean_db
    old = datetime.utcnow() - timedelta(days=5)
    ad = {"id": 1, "slug": "a-ID1", "estate": "FLAT", "dateCreated": "2026-11-18T10:00:00Z", "title": "T",
          "totalPrice": {"value": 500000}, "areaInSquareMeters": 50, "roomsNumber": "TWO", "location": {}}
    pages = {1: {"items": [ad], "pagination": {"totalPages": 2}},
             2: {"items": {"unexpected": "schema"}, "pagination": {"totalPages": 2}}}

    class FakeFetcher:
        stats = {"requests": 1, "retries": 0, "blocked": 0, "browser": 0}

        def get_html(self, url, params=None):
            return '<script id="__NEXT_DATA__" type="application/json">%s</script>' % json.dumps(
                {"props": {"pageProps": {"data": {"searchAds": pages[params["page"]]}}}})

        def dump(self, *a):
            pass

        def close(self):
            pass

    class Oto(Otodom):
        needs_details = False

    monkeypatch.setattr(scraper, "REGISTRY", {"otodom": Oto})
    monkeypatch.setattr(scraper, "get_source", lambda name: Oto())
    monkeypatch.setattr(scraper, "make_fetcher", lambda settings, stop_check=None, dump=False: FakeFetcher())
    monkeypatch.setattr(scraper, "post_process", lambda db, run=None, kind="sale", with_translate=True: u"")
    monkeypatch.setattr(scraper, "translate_after_run", lambda: None)
    for n in (19, 25, 100):
        db.query(Listing).delete()
        db.add_all([Listing(source="otodom", source_id=str(1000 + i), offer_type="sale", url="https://x/%d" % i,
                            title_pl="a", is_active=True, last_seen=old, first_seen=old) for i in range(n)])
        db.commit()
        run = db.get(ScrapeRun, scraper.run_scrape("sale", "otodom"))
        db.expire_all()
        assert run.status == "failed" and not run.full and run.removed == 0, (n, run.message)
        assert u"не список" in run.message
        assert db.query(Listing).filter(Listing.is_active.is_(True), Listing.source_id != "1").count() == n


def test_otodom_page_tail_copy_is_not_a_listing(clean_db):
    """Последний, 73-й элемент каждой страницы Otodom — копия первого: тот же slug, дата
    «1999-02-29», служебный id. С 12.10.2026 id один на сутки — и в одну строку базы за
    прогон писалось до 121 разного объявления (Codex 06.11.2026, F-013: так она попала в дома)."""
    def ad(sid, slug, date):
        return {"id": sid, "slug": slug, "estate": "FLAT", "dateCreated": date, "title": "T",
                "totalPrice": {"value": 500000}, "areaInSquareMeters": 50, "roomsNumber": "TWO", "location": {}}

    first = ad(68593476, "pierwsze-ID4DOio", "2026-11-03T00:51:37Z")
    second = ad(68593477, "drugie-ID4DOip", "2026-11-03T00:51:38Z")
    old_copy = ad(96859347600067, "pierwsze-ID4DOio", "1999-02-29 00:00:01")
    new_copy = ad(9000062281, "pierwsze-ID4DOio", "1999-02-29 00:00:01")
    other_format = ad(77, "pierwsze-ID4DOio", "2030-01-01")      # формат копии снова сменится

    class Fetcher:
        def __init__(self, items):
            self.items = items

        def get_html(self, url, params=None):
            return ('<script id="__NEXT_DATA__" type="application/json">%s</script>' % json.dumps(
                {"props": {"pageProps": {"data": {"searchAds": {"items": self.items, "pagination": {"totalPages": 1}}}}}}))

        def dump(self, *a):
            pass

    for copy in (old_copy, new_copy, other_format):
        src = Otodom()
        pages = list(src.iter_pages("sale", Fetcher([first, second, copy])))
        assert [str(x.source_id) for x in pages[0][2]] == ["68593476", "68593477"]
        assert src.skipped["technical_copy"] == 1
    src = Otodom()
    assert src.parse_item(new_copy, "sale") is None and src.skipped["technical_copy"] == 1


def test_type_change_clears_scores_of_the_old_type(clean_db):
    """F-013 Codex 06.11.2026: upsert менял offer_type, а скидка и доходность квартиры
    оставались у дома навсегда: пересчёты смотрят только на sale."""
    from app import analytics, rent_analytics
    from app.sources.base import RawListing
    db = clean_db
    now = datetime.utcnow()
    l = Listing(source="otodom", source_id="1", offer_type="sale", url="https://x/1", title_pl="a", price_pln=500000.0,
                area=50.0, is_active=True, first_seen=now, last_seen=now, discount_pct=20.0, yield_pct=7.0,
                baseline_sqm=12000.0, rent_median_pln=3000.0, deal_updated_at=now)
    run = ScrapeRun(kind="sale", status="running")
    db.add_all([l, run])
    db.commit()
    same = RawListing(source="otodom", source_id="1", url="https://x/1", offer_type="sale", title="a", price=500000.0)
    scraper.upsert(db, same, run, now, {})
    assert l.discount_pct == 20.0 and l.yield_pct == 7.0           # без смены типа оценки не трогаем
    house = RawListing(source="otodom", source_id="1", url="https://x/1", offer_type="house_sale", title="a", price=500000.0)
    scraper.upsert(db, house, run, now, {})
    db.commit()
    analytics.recompute_deal_scores(db)
    rent_analytics.recompute_yields(db)
    db.refresh(l)
    assert l.offer_type == "house_sale"
    assert l.discount_pct is None and l.yield_pct is None and l.baseline_sqm is None and l.rent_median_pln is None


def test_gone_card_is_not_retried_forever(clean_db):
    """Otodom на снятое объявление отвечает 410 Gone (не 404): карточку больше не просим,
    ошибкой прогона это не считаем. Свежие — по дате подачи, а не по порядку вставки."""
    import httpx

    db = clean_db
    now = datetime.utcnow()
    gone = Listing(source="otodom", source_id="1", offer_type="rent", url="https://x/gone", title_pl="a",
                   is_active=True, details_fetched=False, posted_at=now, first_seen=now - timedelta(minutes=9))
    old = Listing(source="otodom", source_id="2", offer_type="rent", url="https://x/old", title_pl="b",
                  is_active=True, details_fetched=False, posted_at=now - timedelta(days=200), first_seen=now)
    db.add_all([gone, old])
    run = ScrapeRun(kind="rent", status="running")
    db.add(run)
    db.commit()
    asked = []

    class Src:
        name = "otodom"

        def fetch_details(self, raw, fetcher):
            asked.append(raw.url)
            req = httpx.Request("GET", raw.url)
            raise httpx.HTTPStatusError("410", request=req, response=httpx.Response(410, request=req))

    scraper._scrape_details(db, run, Src(), "rent", None, {"details_per_run": "1"}, {})
    assert asked == ["https://x/gone"]                        # поданное сегодня — первым, хотя вставлено раньше
    db.refresh(gone)
    assert gone.details_fetched is True and run.errors == 0
    scraper._scrape_details(db, run, Src(), "rent", None, {"details_per_run": "1"}, {})
    assert asked == ["https://x/gone", "https://x/old"]       # второй раз снятое не запрашивается
    # …а если оно снова в выдаче этого прогона, то не снято: 106 таких жили без описания с 18.09
    gone.last_seen = datetime.utcnow() + timedelta(seconds=1)
    db.commit()
    scraper._scrape_details(db, run, Src(), "rent", None, {"details_per_run": "1"}, {})
    assert asked == ["https://x/gone", "https://x/old", "https://x/gone"]


def test_pause_and_watchdog(clean_db):
    db = clean_db
    until = scraper.set_pause(db, 2)
    assert scraper.paused_until(db) is not None and until > datetime.utcnow()
    scraper.resume(db)
    assert scraper.paused_until(db) is None
    run = ScrapeRun(kind="sale", status="running", last_beat=datetime.utcnow() - timedelta(hours=4))
    db.add(run)
    db.commit()
    assert scraper.close_stale_runs(db) == 1
    assert db.get(ScrapeRun, run.id).status == "failed"


def test_osiedle_by_coordinates(clean_db, monkeypatch):
    """OLX даёт координаты и не даёт осиедле, Otodom даёт оба. Размеченные точки
    Otodom работают картой: сосед по дому получает его осиедле, а на отшибе
    система молчит, а не угадывает."""
    from app import geo_knn

    db = clean_db
    monkeypatch.setattr(geo_knn, "MIN_MAP_POINTS", 10)   # в бою порог 500 точек
    # 12 объявлений Otodom в одном месте (Gaj) и 12 в другом (Jagodno)
    pts = [(51.0800 + i * 0.0002, 17.0300 + i * 0.0002, u"Gaj") for i in range(12)]
    pts += [(51.0500 + i * 0.0002, 17.0600 + i * 0.0002, u"Jagodno") for i in range(12)]
    for i, (la, lo, name) in enumerate(pts):
        db.add(Listing(source="otodom", source_id="o%d" % i, offer_type="sale", is_active=True,
                       lat=la, lon=lo, osiedle=name))
    near = Listing(source="olx", source_id="n1", offer_type="rent", is_active=True,
                   lat=51.0802, lon=17.0302)                      # во дворе у Gaj
    far = Listing(source="olx", source_id="n2", offer_type="rent", is_active=True,
                  lat=51.2000, lon=17.3000)                       # за городом, соседей нет
    no_geo = Listing(source="olx", source_id="n3", offer_type="rent", is_active=True)
    db.add_all([near, far, no_geo])
    db.commit()

    res = geo_knn.fill_missing(db)
    db.refresh(near); db.refresh(far); db.refresh(no_geo)
    assert res["filled"] == 1 and res["unsure"] == 1
    assert near.osiedle == u"Gaj" and near.osiedle_src == "geo"
    assert far.osiedle is None                                    # далеко — молчим
    assert no_geo.osiedle is None                                 # без координат нечего решать
    # свои же догадки в карту не попадают, иначе ошибка расползётся
    assert all(p[2] != "geo" for p in [(0, 0, x[2]) for x in pts])
    assert geo_knn.build_map(db).size == 24


def test_osiedle_not_guessed_from_approximate_olx_point(clean_db, monkeypatch):
    """OLX без точного адреса ставит точку в центр дзельницы (radius 8 км), и
    по ней осиедле угадывалось как по адресу: 25.10.2026 316 квартир со всех
    Кшиков записались в Gaj. Теперь по неточной точке не угадываем, старые такие
    догадки снимаем, с дзельницей продавца не спорим, пустую дзельницу дописываем."""
    from app import geo_knn
    from app.sources.olx import olx_geo_radius

    assert olx_geo_radius({"show_detailed": True, "radius": 0}) == 0
    assert olx_geo_radius({"show_detailed": False, "radius": 8}) == 8
    assert olx_geo_radius({}) == 1                                  # нет точки — не точная

    db = clean_db
    monkeypatch.setattr(geo_knn, "MIN_MAP_POINTS", 10)
    for i in range(12):
        db.add(Listing(source="otodom", source_id="o%d" % i, offer_type="sale", is_active=True,
                       lat=51.0800 + i * 0.0002, lon=17.0300 + i * 0.0002, osiedle=u"Gaj"))
    at = dict(source="olx", offer_type="rent", is_active=True, lat=51.0802, lon=17.0302)
    approx = Listing(source_id="a", geo_radius_km=8, district=u"Krzyki", **at)
    old_guess = Listing(source_id="g", geo_radius_km=8, district=u"Krzyki", osiedle=u"Gaj",
                        osiedle_src="geo", **at)
    other = Listing(source_id="c", geo_radius_km=0, district=u"Fabryczna", **at)   # продавец: другая дзельница
    no_district = Listing(source_id="d", geo_radius_km=0, **at)
    db.add_all([approx, old_guess, other, no_district])
    db.commit()

    res = geo_knn.fill_missing(db)
    for x in (approx, old_guess, other, no_district):
        db.refresh(x)
    assert approx.osiedle is None                                   # центр дзельницы — не адрес
    assert old_guess.osiedle is None and old_guess.osiedle_src is None
    assert other.osiedle is None and other.district == u"Fabryczna"
    assert no_district.osiedle == u"Gaj" and no_district.district == u"Krzyki"
    assert res["conflict"] == 1 and res["dropped"]["approx"] == 1


def test_list_run_does_not_erase_condition_from_card(clean_db):
    """Класс состояния выводится из описания, а описание есть только в карточке.

    Проход по выдаче пересчитывал его на пустом тексте и записывал "unknown"
    поверх честного значения: на боевой базе 24.09.2026 так «невідомо» стало
    у 81% объявлений продажи, и пулы выгодности сравнивали ремонт с бетоном
    в одной корзине. После правки список состояние не трогает, карточка —
    трогает."""
    from app.sources.base import RawListing

    db = clean_db
    run = ScrapeRun(kind="sale", status="running")
    db.add(run)
    db.commit()
    now = datetime.utcnow()

    card = RawListing(source="otodom", source_id="77", url="https://x/77", offer_type="sale",
                      title="Mieszkanie", description="Mieszkanie po generalnym remoncie, gotowe do zamieszkania",
                      area=50.0, rooms_raw="2", price=600000)
    card.needs_details = False
    row = scraper.upsert(db, card, run, now, {})
    db.commit()
    assert row.condition == "renovated"

    # тот же объект, но из ВЫДАЧИ: описания нет
    lst = RawListing(source="otodom", source_id="77", url="https://x/77", offer_type="sale",
                     title="Mieszkanie", area=50.0, rooms_raw="2", price=610000)
    lst.needs_details = True
    scraper.upsert(db, lst, run, now, {})
    db.commit()
    db.refresh(row)
    assert row.condition == "renovated"        # не затёрли
    assert row.price_pln == 610000             # а цену из выдачи взяли

    # карточка сказала иначе — верим карточке
    card2 = RawListing(source="otodom", source_id="77", url="https://x/77", offer_type="sale",
                       title="Mieszkanie", description="Mieszkanie do generalnego remontu",
                       area=50.0, rooms_raw="2", price=610000)
    card2.needs_details = False
    scraper.upsert(db, card2, run, now, {})
    db.commit()
    db.refresh(row)
    assert row.condition == "to_renovate"


def test_developer_price_list_is_marked_as_investment(clean_db):
    """Квартиры одной инвестиции по числам неразличимы: те же комнаты, тот же
    этаж, площадь и цена в пределах погрешности ключа — и склейка собирает их
    в одну карточку. На боевой базе 24.09.2026 самая большая такая группа —
    32 квартиры 40,52…41,49 м² по 504–511 тыс. zł. Разобрать их обратно —
    засорить каталог, оставить как есть — соврать подписью «ще 31 розміщення».
    Поэтому группа помечается, а подпись меняется на «N квартир у цьому
    будинку». Признак — число РАЗНЫХ точных площадей: одну квартиру, поданную
    трижды, так не объяснить."""
    db = clean_db
    now = datetime.utcnow()
    flats = []
    for i in range(6):                       # 40.52, 40.60, 40.68 … — лесенка застройщика
        flats.append(Listing(source="otodom", source_id="d%d" % i, offer_type="sale",
                             url="https://x/d%d" % i, title_pl="Nowa inwestycja",
                             rooms=2, area=40.52 + i * 0.08, floor=1, osiedle="Gaj",
                             price_pln=505000 + i * 300, market="primary", seller_type="agency",
                             seller_name="BIURO", is_active=True, first_seen=now, last_seen=now))
    # та же квартира, поданная трижды: площадей всего две — это дубли, не инвестиция
    for i in range(3):
        flats.append(Listing(source="otodom", source_id="s%d" % i, offer_type="sale",
                             url="https://x/s%d" % i, title_pl="Mieszkanie",
                             rooms=3, area=60.0 if i < 2 else 60.1, floor=4, osiedle="Ołbin",
                             price_pln=800000, market="primary", seller_type="agency",
                             seller_name="BIURO", is_active=True, first_seen=now, last_seen=now))
    db.add_all(flats)
    db.commit()

    stats = dedup.rebuild_groups(db)
    assert stats["investments"] == 1

    ladder = db.query(Listing).filter_by(source_id="d0").one()
    assert ladder.group_size == 6 and ladder.group_kind == "investment"
    repost = db.query(Listing).filter_by(source_id="s0").one()
    assert repost.group_size == 3 and repost.group_kind is None


def test_numeric_key_does_not_glue_different_buildings(clean_db):
    """Codex 28.10.2026 (F-001): g49 склеивал вторичку 2001 г. на ul. Tolkmicka и
    первичку 2028 г. на Alei Śliwowej (55,50 и 56,11 м², 639 000 и 639 900 zł) —
    вторая квартира пряталась как дубль. Но тот же дом с годом 1900 у одного
    агентства и 1910 у другого — одна квартира, и прайс застройщика до злотого — тоже."""
    db = clean_db
    now = datetime.utcnow()

    def flat(sid, price, year, lat, lon, area=55.5, osiedle=u"Krzyki-Partynice"):
        return Listing(source="otodom", source_id=sid, offer_type="sale", url="https://x/" + sid, rooms=2,
                       area=area, floor=1, price_pln=price, build_year=year, lat=lat, lon=lon,
                       osiedle=osiedle, is_active=True, first_seen=now, last_seen=now)

    a = flat("a", 639000.0, 2001, 51.080, 17.020)
    b = flat("b", 639900.0, 2028, 51.060, 17.060, area=56.11)          # другой дом, 3+ км
    c1 = flat("c1", 590000.0, 1900, 51.124, 17.0295)                   # каменица: агентства
    c2 = flat("c2", 595000.0, 1910, 51.124, 17.0296)                   # пишут разный год
    d1 = flat("d1", 385303.0, 2027, 51.1356, 16.9252)                  # прайс застройщика —
    d2 = flat("d2", 385302.75, 2027, 51.1204, 16.9286)                 # метка «улетела» на 2 км
    # F-001 Codex 03.11.2026: «до злотого» прощает расстояние, но не 27 лет разницы
    e1 = flat("e1", 650123.0, 2001, 51.080, 17.100, area=60.0)
    e2 = flat("e2", 650124.0, 2028, 51.100, 17.090, area=60.0)         # ~2,4 км
    # 1 099 999 / 1 100 000 — не прайс: разные улицы, 2012 и 2018 г., 737 м (3898/36794)
    f1 = flat("f1", 1099999.0, 2012, 51.0802, 17.0634, area=68.0)
    f2 = flat("f2", 1100000.0, 2018, 51.0785, 17.0532, area=68.38)
    # а прайс застройщика «…999» с копейками — тот же юнит (868 999 / 868 999,9 на бою)
    g1 = flat("g1", 908999.0, 2026, 51.100, 17.000, area=80.0)
    g2 = flat("g2", 908999.8, 2026, 51.105, 17.005, area=79.94)
    db.add_all([a, b, c1, c2, d1, d2, e1, e2, f1, f2, g1, g2])
    db.commit()
    res = dedup.rebuild_groups(db)
    for x in (a, b, c1, c2, d1, d2, e1, e2, f1, f2, g1, g2):
        db.refresh(x)
    assert a.dedup_group != b.dedup_group and a.is_representative and b.is_representative
    assert c1.dedup_group == c2.dedup_group
    assert d1.dedup_group == d2.dedup_group
    assert e1.dedup_group != e2.dedup_group and f1.dedup_group != f2.dedup_group
    assert g1.dedup_group == g2.dedup_group
    assert res["refused"] >= 3


def test_houses_parse_separately_from_flats():
    """Дома (№12, 03.11.2026) — свои типы сделки: в выдаче домов берём HOUSE, в
    выдаче квартир HOUSE не берём; у OLX «area» дома — участок, а floor_select —
    этажность дома, не этаж квартиры (живой ответ 03.11.2026)."""
    from app.sources.otodom import Otodom
    from app.sources.olx import Olx
    o = Otodom()
    it = {"id": 1, "estate": "HOUSE", "slug": "dom-ID1", "title": "Dom", "totalPrice": {"value": 1500000},
          "areaInSquareMeters": 150, "terrainAreaInSquareMeters": 600, "roomsNumber": "FIVE",
          "location": {}}
    r = o.parse_item(it, "house_sale")
    assert r is not None and r.offer_type == "house_sale" and r.plot_area == 600
    assert o.parse_item(it, "sale") is None and o.skipped["other_estate"] == 1
    flat = dict(it, estate="FLAT")
    assert o.parse_item(flat, "house_sale") is None
    x = Olx().parse_item({"id": 5, "url": "https://www.olx.pl/d/oferta/dom", "title": "Dom", "params": [
        {"key": "price", "value": {"value": 799000, "currency": "PLN"}},
        {"key": "m", "value": {"key": "104.82"}},
        {"key": "area", "value": {"key": "485"}},
        {"key": "floor_select", "value": {"key": "floor_1", "label": "Jednopiętrowy"}}]}, "house_sale")
    assert x.plot_area == 485 and x.area == 104.82 and x.floor_raw is None
    from app.normalize import normalize
    assert normalize(r)["plot_area"] == 600
    # цена в поле участка (живое объявление 03.11.2026) — участок не верим
    r.plot_area = r.price
    assert normalize(r)["plot_area"] is None
    r.plot_area = 0.06                    # гектары вместо м²
    assert normalize(r)["plot_area"] is None
    r.plot_area = 10.9                    # садик таунхауса — настоящий
    assert normalize(r)["plot_area"] == 10.9
