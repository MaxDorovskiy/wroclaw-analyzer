# -*- coding: utf-8 -*-
import json

from fastapi.testclient import TestClient

from app import analytics, dedup, rent_analytics
from app.config import SECRET_MASK
from app.main import app
from app.models import Listing
from demo_seed import seed


def test_seed_and_analytics(clean_db):
    db = clean_db
    n = seed(db, n_sale=400, n_rent=160, rnd=7, post=False)
    assert n["sale"] == 400 and n["rent"] == 160
    dedup.rebuild_groups(db)
    res = analytics.recompute_deal_scores(db)
    assert res["scored"] > 300
    # заведомо дешёвое объявление (генератор кладёт его с id-меткой в note)
    cheap = db.query(Listing).filter(Listing.note == "seed:cheap").first()
    assert cheap.discount_pct is not None and cheap.discount_pct >= 8, cheap.discount_pct
    coef = res["area_coef"]
    assert "45-60 м²" in coef and coef["45-60 м²"] == 1.0
    ry = rent_analytics.recompute_yields(db)
    assert ry["scored"] > 200
    y = [l.yield_pct for l in db.query(Listing).filter(Listing.yield_pct.isnot(None)).all()]
    assert 2 < sorted(y)[len(y) // 2] < 10        # медиана доходности в разумных пределах
    st = analytics.stats(db, "sale", "osiedle")
    assert st["rows"] and st["rows"][0]["median_sqm"] > 5000
    idx = analytics.price_index(db, "month", "sale")
    assert idx["points"] and idx["points"][0]["index"] == 100.0
    tr = analytics.trends(db, 8, "sale")
    assert len(tr["points"]) == 8
    # по осиедле синтетика слишком тонкая (44 осиедле × 4 комнаты при 160 арендах),
    # поэтому топ проверяем по дзельницам
    top = rent_analytics.yield_top(db, "district", None, 5, 5)
    assert top["rows"] and 1 < top["rows"][0]["yield_pct"] < 15


def test_api_roundtrip(clean_db):
    db = clean_db
    seed(db, n_sale=150, n_rent=60, rnd=3, post=True)
    with TestClient(app) as c:
        s = c.get("/api/summary").json()
        assert s["sale"]["active"] > 100 and s["rent"]["active"] > 40
        r = c.get("/api/listings?rooms=2,3&per_page=10&sort=price_sqm&order=asc").json()
        assert r["total"] > 0 and all(x["rooms"] in (2, 3) for x in r["items"])
        assert r["items"][0]["price_per_m2"] <= r["items"][-1]["price_per_m2"]
        first = r["items"][0]
        assert first["osiedle_uk"] and first["condition_uk"] and first["district_uk"]
        full = c.get("/api/listings/%d" % first["id"]).json()
        for key in ("description_pl", "characteristics", "price_history", "dupes", "deal_explain", "rent_explain"):
            assert key in full
        assert c.post("/api/listings/%d/favorite" % first["id"], json={}).json()["is_favorite"] is True
        assert c.get("/api/listings?favorites=1").json()["total"] == 1
        assert c.post("/api/listings/%d/manual" % first["id"], json={"osiedle": "Nibylandia"}).status_code == 400
        m = c.post("/api/listings/%d/manual" % first["id"], json={"osiedle": "Gaj", "condition": "to_renovate", "note": "x"}).json()
        assert m["osiedle"] == "Gaj" and m["condition"] == "to_renovate" and m["osiedle_src"] == "manual"
        deals = c.get("/api/listings?only_deals=1").json()
        assert all(x["discount_pct"] >= 10 for x in deals["items"])
        rent = c.get("/api/listings?offer_type=rent&per_page=5").json()
        assert rent["total"] > 0 and rent["items"][0]["offer_type"] == "rent"
        geo = c.get("/api/geo").json()
        assert sum(d["sale_active"] for d in geo["districts"]) > 0
        assert c.get("/api/stats?level=district").json()["rows"]
        assert c.get("/api/price_index").json()["points"]
        contacts = c.get("/api/contacts?offer_type=all").json()
        assert contacts["total"] > 0 and contacts["items"][0]["seller_key"]
        owners = c.get("/api/contacts?seller_type=private").json()
        assert all(x["seller_type"] == "private" for x in owners["items"])
        assert c.get("/api/contacts/export?format=csv").status_code == 200
        assert c.get("/api/export?format=xlsx&rooms=2").status_code == 200
        # настройки: секреты маскируются и не перетираются маской
        assert c.post("/api/settings", json={"translate_anthropic_key": "sk-test", "bogus": "1"}).json()["saved"] == ["translate_anthropic_key"]
        st = c.get("/api/settings").json()
        assert st["translate_anthropic_key"] == SECRET_MASK
        c.post("/api/settings", json={"translate_anthropic_key": SECRET_MASK})
        from app.settings_store import get_setting
        assert get_setting(db, "translate_anthropic_key") == "sk-test"
        # пауза
        assert c.post("/api/scrape/pause", json={"hours": 1}).json()["paused_until"]
        assert c.post("/api/scrape?kind=sale").status_code == 409
        assert c.post("/api/scrape/resume").json()["paused_until"] is None
        assert c.get("/api/translate/status").json()["provider"] == "ollama"
        assert c.get("/api/runs").status_code == 200


def test_favorites_are_per_user(clean_db, monkeypatch):
    """Обране у каждого логина своё: раньше был один флаг listings.is_favorite,
    и снятая Юлией звезда исчезала бы у владельца."""
    from app.models import Favorite

    db = clean_db
    seed(db, n_sale=40, n_rent=10, rnd=5, post=False)
    # старая база: общий список обраного переносится владельцу один раз
    legacy = db.query(Listing).order_by(Listing.id).first()
    legacy.is_favorite = True
    db.commit()
    monkeypatch.setenv("WRO_WEB_USERS", "admin:s1;yulia:s2")
    monkeypatch.delenv("WRO_WEB_PASS", raising=False)
    with TestClient(app) as c:
        a = {"auth": ("admin", "s1")}
        y = {"auth": ("yulia", "s2")}
        assert db.query(Favorite).filter_by(user="admin").count() == 1      # перенос при старте
        ids = [x["id"] for x in c.get("/api/listings?per_page=3", **a).json()["items"]]
        mine, hers = ids[0], ids[1]
        assert c.post("/api/listings/%d/favorite" % mine, json={}, **a).json()["is_favorite"] is True
        assert c.post("/api/listings/%d/favorite" % hers, json={}, **y).json()["is_favorite"] is True
        # у каждого в списке только своё
        aids = {x["id"] for x in c.get("/api/listings?favorites=1&per_page=50", **a).json()["items"]}
        yids = {x["id"] for x in c.get("/api/listings?favorites=1&per_page=50", **y).json()["items"]}
        assert mine in aids and hers not in aids
        assert yids == {hers}
        # звезда в строке — своя: одно и то же объявление у них разное
        row_a = [x for x in c.get("/api/listings?per_page=3", **a).json()["items"] if x["id"] == hers][0]
        row_y = [x for x in c.get("/api/listings?per_page=3", **y).json()["items"] if x["id"] == hers][0]
        assert row_a["is_favorite"] is False and row_y["is_favorite"] is True
        assert c.get("/api/listings/%d" % hers, **y).json()["is_favorite"] is True
        assert c.get("/api/listings/%d" % hers, **a).json()["is_favorite"] is False
        # снятие у одного не трогает другого
        assert c.post("/api/listings/%d/favorite" % hers, json={"value": False}, **y).json()["is_favorite"] is False
        assert c.get("/api/listings?favorites=1", **a).json()["total"] == 2   # legacy + mine
        # владелец видит список Юлии, она его — нет
        c.post("/api/listings/%d/favorite" % hers, json={}, **y)
        assert {x["id"] for x in c.get("/api/listings?favorites=1&fav_user=yulia", **a).json()["items"]} == {hers}
        assert c.get("/api/listings?favorites=1&fav_user=admin", **y).status_code == 403
        users = c.get("/api/favorites/users", **a).json()
        assert {u["user"]: u["count"] for u in users["users"]} == {"admin": 2, "yulia": 1}
        assert c.get("/api/favorites/users", **y).json()["users"] == [{"user": "yulia", "count": 1}]
        # «Обране» показывает продажу и аренду одним списком
        rent_id = c.get("/api/listings?offer_type=rent&per_page=1", **a).json()["items"][0]["id"]
        c.post("/api/listings/%d/favorite" % rent_id, json={}, **a)
        got = c.get("/api/listings?favorites=1&offer_type=all&sort=fav&per_page=50", **a).json()
        assert got["items"][0]["id"] == rent_id                              # последнее добавленное — первым
        assert {x["offer_type"] for x in got["items"]} == {"sale", "rent"}


def test_profile_and_presentation(clean_db, monkeypatch):
    """Підбірка для клієнта: контакти — ТОГО, хто надсилає, мова на вибір.
    Chromium у тесті не запускаємо: перевіряємо HTML, який іде йому на вхід."""
    from app import presentation
    from app.models import UserProfile

    db = clean_db
    seed(db, n_sale=30, n_rent=10, rnd=9, post=False)
    monkeypatch.setenv("WRO_WEB_USERS", "admin:s1;yulia:s2")
    monkeypatch.delenv("WRO_WEB_PASS", raising=False)
    made = {}
    monkeypatch.setattr(presentation, "render_pdf", lambda h, **kw: made.setdefault("html", h) and b"" or b"%PDF-1.4 fake")
    with TestClient(app) as c:
        a, y = {"auth": ("admin", "s1")}, {"auth": ("yulia", "s2")}
        # визитка: своя у каждого, чужую никто не получает
        assert c.get("/api/profile", **y).json()["display_name"] == "yulia"
        saved = c.post("/api/profile", json={
            "display_name": u"Юлія Коваленко", "phone": "+48600100200",
            "email": "y@example.com", "agency": u"Оренда", "pres_lang": "pl"}, **y).json()
        assert saved["phone"] == "+48600100200" and saved["pres_lang"] == "pl"
        assert c.get("/api/profile", **a).json()["display_name"] == "admin"      # владельца не тронули
        assert db.get(UserProfile, "yulia").email == "y@example.com"

        rent = c.get("/api/listings?offer_type=rent&per_page=2", **y).json()["items"]
        sale = c.get("/api/listings?offer_type=sale&per_page=1", **y).json()["items"]
        ids = [rent[1]["id"], sale[0]["id"], rent[0]["id"]]
        r = c.post("/api/presentation", json={"ids": ids, "lang": "uk",
                                              "comment": u"Пані Олено, ось варіанти"}, **y)
        assert r.status_code == 200 and r.content.startswith(b"%PDF")
        assert "attachment" in r.headers["content-disposition"]
        html = made["html"]
        assert u"Юлія Коваленко" in html and "+48600100200" in html and u"Оренда" in html
        assert u"Пані Олено" in html
        assert u"Підбірка квартир" in html and u"Кімнат" in html          # украинские подписи
        # порядок — как выбрали, а не как в базе
        assert [html.index(u"%d / 3" % i) for i in (1, 2, 3)] == sorted(
            [html.index(u"%d / 3" % i) for i in (1, 2, 3)])
        # польская версия: подписи и тексты площадки
        made.clear()
        c.post("/api/presentation", json={"ids": ids[:1], "lang": "pl"}, **y)
        assert u"Wybrane mieszkania" in made["html"] and u"Pokoje" in made["html"]
        assert u"Кімнат" not in made["html"]
        # границы
        assert c.post("/api/presentation", json={"ids": []}, **y).status_code == 400
        assert c.post("/api/presentation", json={"ids": ids, "lang": "de"}, **y).status_code == 400
        assert c.post("/api/presentation", json={"ids": list(range(1, 40))}, **y).status_code == 400
        # действие видно владельцу в журнале
        acts = [x["action"] for x in c.get("/api/activity?user=yulia", **a).json()["rows"]]
        assert "presentation" in acts


def test_users_roles_and_activity(clean_db, monkeypatch):
    db = clean_db
    seed(db, n_sale=30, n_rent=10, rnd=11, post=False)
    monkeypatch.setenv("WRO_WEB_USERS", "admin:secret1;yulia:secret2")
    monkeypatch.delenv("WRO_WEB_PASS", raising=False)
    with TestClient(app) as c:
        assert c.get("/api/listings").status_code == 401                  # без входа — нельзя
        y = {"auth": ("yulia", "secret2")}
        a = {"auth": ("admin", "secret1")}
        assert c.get("/api/me", **y).json() == {"user": "yulia", "role": "viewer", "users": None}
        lid = c.get("/api/listings?per_page=1", **y).json()["items"][0]["id"]
        assert c.get("/api/listings/%d" % lid, **y).status_code == 200
        assert c.post("/api/listings/%d/favorite" % lid, json={}, **y).status_code == 200
        assert c.post("/api/settings", json={"deal_threshold_pct": "5"}, **y).status_code == 403
        assert c.get("/api/settings", **y).status_code == 403
        assert c.post("/api/scrape", **y).status_code == 403
        assert c.get("/api/activity", **y).status_code == 403
        act = c.get("/api/activity?user=yulia", **a).json()
        actions = [r["action"] for r in act["rows"]]
        assert "view_card" in actions and "favorite" in actions and "search" in actions
        card = [r for r in act["rows"] if r["action"] == "view_card"][0]
        assert card["listing_id"] == lid and card["listing"]["title"]
        assert act["per_user"]["yulia"] >= 3
        assert c.get("/api/me", **a).json()["users"] == ["admin", "yulia"]
        assert c.get("/api/health").status_code == 200                    # проверка живости без входа
        import re as _re
        from app.config import BASE_DIR
        h = c.get("/api/health").json()                                   # R-007: с каким кодом поднят
        # в выгрузке для аудитора .git нет: коммит пуст, а не выдуман (R-010 Codex 06.11.2026)
        assert ("frontend" in h and _re.match(r"^[0-9a-f]{12}$", h["commit"])
                if (BASE_DIR / ".git").exists() else h["commit"] == "")


def test_yield_ignores_prices_that_are_not_flat_prices(clean_db):
    """Доходность считалась для ЛЮБОЙ цены, лишь бы была площадь.

    На боевой базе 09.10.2026 из-за этого в «Найкраща дохідність» на главном
    экране первыми шли не квартиры: торговое место за 1500 zł (931% годовых),
    доля 3/32 в квартире за 30 150 zł и объявление на 149 000 zł за 118 м²
    (48,8%). У выгодности такой фильтр был с самого начала (_sane: 4–40 тыс.
    zł/м²), у доходности — нет."""
    from datetime import datetime

    db = clean_db
    now = datetime.utcnow()
    # нормальная аренда, чтобы было с чем сравнивать
    for i in range(8):
        db.add(Listing(source="otodom", source_id="r%d" % i, offer_type="rent",
                       url="https://x/r%d" % i, title_pl="Wynajem", rooms=2, area=50.0,
                       price_pln=3000.0, osiedle="Gaj", district="Krzyki", is_active=True,
                       is_representative=True, first_seen=now, last_seen=now))
    normal = Listing(source="otodom", source_id="s1", offer_type="sale", url="https://x/s1",
                     title_pl="Mieszkanie", rooms=2, area=50.0, price_pln=650000.0,
                     osiedle="Gaj", district="Krzyki", is_active=True, is_representative=True,
                     first_seen=now, last_seen=now)
    junk = Listing(source="olx", source_id="s2", offer_type="sale", url="https://x/s2",
                   title_pl="Sprzedam stoisko", rooms=1, area=14.0, price_pln=1500.0,
                   osiedle="Gaj", district="Krzyki", is_active=True, is_representative=True,
                   first_seen=now, last_seen=now)
    db.add_all([normal, junk])
    db.commit()

    rent_analytics.recompute_yields(db)
    db.refresh(normal)
    db.refresh(junk)
    assert normal.yield_pct is not None and 0 < normal.yield_pct < 30
    assert junk.yield_pct is None          # 107 zł/м² — это не цена квартиры


def test_group_representative_is_a_live_listing(clean_db):
    """Представителем группы становилось СНЯТОЕ размещение, если цены нет ни
    у кого: каталог показывает is_active И is_representative, и живая квартира
    пропадала из выдачи. На боевой базе 09.10.2026 так пряталась группа g7327
    («запытайте о цене» на обоих размещениях)."""
    from datetime import datetime

    db = clean_db
    now = datetime.utcnow()
    gone = Listing(source="otodom", source_id="g1", offer_type="sale",
                   url="https://www.otodom.pl/pl/oferta/x-IDg1",
                   title_pl="Mieszkanie", rooms=3, area=60.0, osiedle="Gaj", district="Krzyki",
                   external_url=None, is_active=False, first_seen=now, last_seen=now)
    live = Listing(source="olx", source_id="g2", offer_type="sale", url="https://x/g2",
                   title_pl="Mieszkanie", rooms=3, area=60.0, osiedle="Gaj", district="Krzyki",
                   external_url="https://www.otodom.pl/pl/oferta/x-IDg1", is_active=True,
                   first_seen=now, last_seen=now)
    db.add_all([gone, live])
    db.commit()
    # цены нет ни у одного — именно этот случай и ломался
    dedup.rebuild_groups(db)
    db.refresh(gone)
    db.refresh(live)
    assert gone.dedup_group == live.dedup_group        # склеились по зеркалу
    assert live.is_representative is True and gone.is_representative is False


def test_price_drop_is_stored_and_sortable(clean_db):
    """Сортировка «Зміни ціни» была привязана к discount_pct — то есть молча
    сортировала по скидке, а не по изменению цены. Падение считалось только
    на лету по показанной странице и в базе не хранилось, поэтому блок
    «Знизили ціну» на главном экране показывал квартиры, у которых цена вообще
    не менялась (NULL идут первыми при сортировке по возрастанию)."""
    from datetime import datetime, timedelta

    from app.models import PriceHistory

    db = clean_db
    now = datetime.utcnow()
    dropped = Listing(source="otodom", source_id="d1", offer_type="sale", url="https://x/d1",
                      title_pl="Mieszkanie", rooms=2, area=50.0, price_pln=540000.0,
                      is_active=True, is_representative=True, first_seen=now, last_seen=now)
    steady = Listing(source="otodom", source_id="d2", offer_type="sale", url="https://x/d2",
                     title_pl="Mieszkanie", rooms=2, area=50.0, price_pln=600000.0,
                     is_active=True, is_representative=True, first_seen=now, last_seen=now)
    db.add_all([dropped, steady])
    db.commit()
    db.add_all([
        PriceHistory(listing_id=dropped.id, price_pln=600000.0, seen_at=now - timedelta(days=5)),
        PriceHistory(listing_id=dropped.id, price_pln=540000.0, seen_at=now),
        PriceHistory(listing_id=steady.id, price_pln=600000.0, seen_at=now - timedelta(days=5)),
    ])
    db.commit()

    res = analytics.recompute_price_drops(db)
    assert res["changed"] == 1
    db.refresh(dropped)
    db.refresh(steady)
    assert dropped.price_drop_pct == -10.0
    assert steady.price_drop_pct is None            # цена не менялась — это НЕ «ноль процентов»

    client = TestClient(app)
    r = client.get("/api/listings", params={"dropped": 1, "sort": "price_drop", "order": "asc"})
    assert r.status_code == 200
    ids = [x["id"] for x in r.json()["items"]]
    assert ids == [dropped.id]                      # тот, у кого цена не менялась, в список не попал


def test_owner_questions(clean_db, monkeypatch):
    """Раздел «Питання до мене»: владелец отвечает на сайте, номера — те же,
    что в чате (правило владельца 27.09.2026). Раздел его личный: роль
    «перегляд» туда не ходит."""
    from app import questions
    from app.models import OwnerQuestion

    db = clean_db
    assert questions.seed(db) == len(questions.SEED)
    assert questions.seed(db) == 0                 # повторный запуск ничего не трогает

    client = TestClient(app)
    r = client.get("/api/questions")
    assert r.status_code == 200
    body = r.json()
    nums = [q["num"] for q in body["items"]]
    assert nums[0] == 5 and body["open"] == 1      # ждущие — первыми, сделанное в конце
    assert body["items"][-1]["status"] == "done"

    # ответ с сайта
    r = client.post("/api/questions/5/answer", json={"answer": "так, перезапускай"})
    assert r.status_code == 200 and r.json()["status"] == "answered"
    assert r.json()["answered_via"] == u"сайт"
    assert client.get("/api/questions").json()["open"] == 0
    assert client.get("/api/summary").json()["questions_open"] == 0

    # пустой ответ не принимаем, несуществующий номер — 404
    assert client.post("/api/questions/5/answer", json={"answer": "  "}).status_code == 400
    assert client.post("/api/questions/999/answer", json={"answer": "да"}).status_code == 404

    # отложить и вернуть
    assert client.post("/api/questions/5/status", json={"status": "deferred"}).json()["status"] == "deferred"
    assert client.post("/api/questions/5/status", json={"status": "open"}).json()["status"] == "open"
    # сделанное обратно не открываем, выдуманный статус не принимаем
    assert client.post("/api/questions/1/status", json={"status": "open"}).status_code == 400
    assert client.post("/api/questions/5/status", json={"status": "bogus"}).status_code == 400

    # новый вопрос берёт следующий свободный номер
    num = questions.add(db, u"Тема", u"Питання?")
    assert num == max(n for n, *_ in questions.SEED) + 1
    questions.mark_done(db, num, u"зроблено")
    assert db.get(OwnerQuestion, num).status == "done"


def test_bad_url_params_are_400_not_500(clean_db):
    """Мусор в адресе — это ошибка запроса, а не поломка сервера.

    `?page=abc`, `?price_min=abc`, `?first_seen_days=nan` и номер длиной в
    20 знаков валили ручку в 500 (проверка 10.10.2026): старая ссылка или
    опечатка выглядели как «сайт сломался». nan отсекаем отдельно — float()
    его принимает, а SQLite потом молча сравнивает с ним и всегда неверно."""
    client = TestClient(app)
    for q in ({"page": "abc"}, {"price_min": "abc"}, {"first_seen_days": "nan"},
              {"per_page": "nan"}, {"area_max": "inf"}):
        r = client.get("/api/listings", params=q)
        assert r.status_code == 400, (q, r.status_code)
        assert "detail" in r.json()
    assert client.get("/api/listings/99999999999999999999").status_code == 404

    # годные значения по-прежнему работают, в том числе отрицательные и пустые
    for q in ({}, {"page": 1}, {"price_min": "500000"}, {"first_seen_days": "1"},
              {"discount_min": "-5"}, {"price_min": ""}):
        assert client.get("/api/listings", params=q).status_code == 200, q

    # глубина тренда ограничена: иначе запрос считался минутами
    r = client.get("/api/trends", params={"weeks": 99999})
    assert r.status_code == 200


def test_room_rentals_are_not_in_rent_median():
    """Комната на съём попадала в медиану аренды квартир: ставка за одну
    комнату при площади всей квартиры (1000 zł за 62 м²). На узком уровне
    (5-8 объявлений) одна такая строка сдвигала медиану. Признак — ТОЛЬКО
    единственное число «pokój»: «2 pokoje do wynajęcia» — это двушка."""
    from app.rent_analytics import is_room_rental as room
    assert room(u"Pok\xf3j do wynajęcia")
    assert room(u"Wynajmę pok\xf3j dla dziewczyny")
    assert room(u"pok\xf3j w mieszkaniu w willi")
    assert room(u"miejsce w pokoju dla studentki")
    # целые квартиры
    assert not room(u"Mieszkanie 3 pokoje na wynajem 61m")
    assert not room(u"Wynajmę 3 pokoje (60m2), balkon")
    assert not room(u"Kawalerka, pok\xf3j z aneksem")
    assert not room(u"Wyjątkowe 2 Pokoje | Pok\xf3j Kąpielowy")
    assert not room(u"1400 zł/pok\xf3j | 4 pokoje")
    assert not room(u"1 pok\xf3j, 30 m2")


def test_renovation_flats_compared_with_their_own_class(clean_db):
    """Квартиру под ремонт сравнивали со смешанным пулом, где в основном уже
    отремонтированные: она выглядела «на 15-30% дешевле рынка» ровно на
    стоимость ремонта. 15.10.2026 из 208 «выгодных» квартир под ремонт 162
    (78%) получили скидку именно так. Теперь сначала — такие же квартиры под
    ремонт (хоть и на уровне места пошире), смешанный пул — последним."""
    import json
    from datetime import datetime

    db = clean_db
    now = datetime.utcnow()
    rows = []
    # в осиедле: 12 отремонтированных по 15 000 zł/м² и 2 под ремонт
    for i in range(12):
        rows.append(Listing(source="otodom", source_id="r%d" % i, offer_type="sale", url="https://x/r%d" % i,
                            title_pl="M", rooms=2, area=50.0, price_pln=750000.0, condition="renovated",
                            market="secondary", osiedle="Gaj", district="Krzyki",
                            is_active=True, is_representative=True, first_seen=now, last_seen=now))
    # в дзельнице: ещё 12 под ремонт по 11 000 zł/м² (это и есть честная база)
    for i in range(12):
        rows.append(Listing(source="otodom", source_id="t%d" % i, offer_type="sale", url="https://x/t%d" % i,
                            title_pl="M", rooms=2, area=50.0, price_pln=550000.0, condition="to_renovate",
                            market="secondary", osiedle="Huby", district="Krzyki",
                            is_active=True, is_representative=True, first_seen=now, last_seen=now))
    target = Listing(source="otodom", source_id="x", offer_type="sale", url="https://x/x", title_pl="M",
                     rooms=2, area=50.0, price_pln=560000.0, condition="to_renovate", market="secondary",
                     osiedle="Gaj", district="Krzyki", is_active=True, is_representative=True,
                     first_seen=now, last_seen=now)
    rows.append(target)
    db.add_all(rows)
    db.commit()

    analytics.recompute_deal_scores(db)
    db.refresh(target)
    key = analytics.split_key(target.baseline_level, json.loads(target.baseline_key))
    assert key[2] == "to_renovate"                  # сравнили с такими же, а не со смешанным
    # 560 тыс. против медианы 550 тыс. у квартир под ремонт — это НЕ выгода;
    # против смешанного пула (в основном 750 тыс.) вышло бы «−25%»
    assert target.discount_pct is not None and target.discount_pct < 5


def test_old_stock_bare_compared_with_renovation_not_new_builds(clean_db):
    """«Do wykończenia» на вторичке в старом доме сравнивали с бетоном от
    застройщика — а этот пул почти весь из новостроек (13 864 zł/м² против
    10 606 у такой же квартиры до 1950 г.). Каменица «do własnego wykończenia»
    получала «скидку» 26,6%. Теперь старый фонд сравнивается с «под ремонт»,
    а перепродажа бетона в новостройке — по-прежнему с бетоном."""
    import json
    from datetime import datetime

    db = clean_db
    now = datetime.utcnow()

    def flat(sid, price, cond, market, year, osiedle="Ołbin"):
        return Listing(source="otodom", source_id=sid, offer_type="sale", url="https://x/" + sid, title_pl="M",
                       rooms=2, area=50.0, price_pln=price, condition=cond, market=market, build_year=year,
                       osiedle=osiedle, district="Śródmieście", is_active=True, is_representative=True,
                       first_seen=now, last_seen=now)

    rows = [flat("n%d" % i, 700000.0, "developer_bare", "primary", 2025) for i in range(12)]   # 14 000 zł/м²
    rows += [flat("t%d" % i, 500000.0, "to_renovate", "secondary", 1930) for i in range(12)]   # 10 000 zł/м²
    old = flat("old", 520000.0, "developer_bare", "secondary", 1930)
    new = flat("new", 690000.0, "developer_bare", "secondary", 2022)
    db.add_all(rows + [old, new])
    db.commit()

    analytics.recompute_deal_scores(db)
    db.refresh(old)
    db.refresh(new)
    assert analytics.split_key(old.baseline_level, json.loads(old.baseline_key))[2] == "to_renovate"
    assert old.discount_pct < 5                      # против новостроек было бы «−25,7%»
    assert old.condition == "developer_bare"         # показанное состояние не трогаем
    assert analytics.split_key(new.baseline_level, json.loads(new.baseline_key))[2] == "developer_bare"


def test_old_house_not_a_deal_just_for_its_age(clean_db):
    """Скидка во многом измеряла возраст дома: «выгодными» (≥15%) были 38%
    квартир вторички в домах до 1945 г. и 4% в новостройках (копия
    15.10.2026). Теперь — сначала дома той же эпохи (если их ≥10), а пул всех
    эпох — с поправкой на возраст."""
    import json
    from datetime import datetime

    db = clean_db
    now = datetime.utcnow()

    def flat(sid, price, year):
        return Listing(source="otodom", source_id=sid, offer_type="sale", url="https://x/" + sid, title_pl="M",
                       rooms=2, area=50.0, price_pln=price, condition="renovated", market="secondary",
                       build_year=year, osiedle="Ołbin", district="Śródmieście", is_active=True,
                       is_representative=True, first_seen=now, last_seen=now)

    rows = [flat("o%d" % i, 500000.0, 1905) for i in range(12)]      # каменицы: 10 000 zł/м²
    rows += [flat("n%d" % i, 700000.0, 2021) for i in range(12)]     # новостройки: 14 000 zł/м²
    target = flat("x", 500000.0, 1910)
    db.add_all(rows + [target])
    db.commit()

    analytics.recompute_deal_scores(db)
    db.refresh(target)
    key = analytics.split_key(target.baseline_level, json.loads(target.baseline_key))
    assert key[3] == "<1945"                          # сравнили с такими же старыми домами
    assert abs(target.discount_pct) < 5               # против смеси с новостройками было бы «−16,7%»


def test_split_key_reads_old_and_new_format():
    assert analytics.split_key("osiedle_rooms", ["Ołbin", 2, "secondary", "renovated", "<1945"]) == \
        (["Ołbin", 2], "secondary", "renovated", "<1945")
    # ключи без эпохи лежат в базе до первого пересчёта новым кодом
    assert analytics.split_key("city", ["any", "mixed"]) == ([], "any", "mixed", "any")
    assert analytics.split_key("district", ["Krzyki"]) is None


def test_second_admin_and_every_change_is_logged(clean_db, monkeypatch):
    """Владелец 27.10.2026 дал аудитору Codex права администратора — с условием,
    что каждое действие каждого логина видно в журнале. До этого смена настроек
    в журнал не попадала вовсе, а отказы (403) не писались."""
    db = clean_db
    seed(db, n_sale=20, n_rent=5, rnd=12, post=False)
    monkeypatch.setenv("WRO_WEB_USERS", "admin:secret1;yulia:secret2;codex:secret3")
    monkeypatch.setenv("WRO_WEB_ADMINS", "codex")
    monkeypatch.delenv("WRO_WEB_PASS", raising=False)
    with TestClient(app) as c:
        a, y, x = {"auth": ("admin", "secret1")}, {"auth": ("yulia", "secret2")}, {"auth": ("codex", "secret3")}
        assert c.get("/api/me", **x).json()["role"] == "admin"
        assert c.get("/api/me", **y).json()["role"] == "viewer"
        assert c.post("/api/settings", json={"deal_threshold_pct": "12"}, **x).status_code == 200
        assert c.post("/api/settings", json={"deal_threshold_pct": "5"}, **y).status_code == 403
        rows = c.get("/api/activity", **a).json()["rows"]
        mine = [r for r in rows if r["user"] == "codex" and r["action"] == "settings"]
        assert mine and mine[0]["status"] == 200 and "deal_threshold_pct" in mine[0]["note"] and "12" in mine[0]["note"]
        denied = [r for r in rows if r["user"] == "yulia" and r["action"] == "settings"]
        assert denied and denied[0]["status"] == 403


def test_codex_f002_f006_f007_f008_f009(clean_db, monkeypatch):
    """Находки Codex 28.10.2026: правка состояния пересчитывает оценки (F-002),
    отказы на чтение и неверный вход пишутся в журнал (F-006), экспорт не
    превращает текст в формулу (F-007), огромный page — 400, а не 500 (F-008),
    служебный ключ площадки не показывается в карточке (F-009)."""
    import io
    import json
    from app import main as M
    from app.models import AccessLog

    db = clean_db
    seed(db, n_sale=60, n_rent=80, rnd=13, post=True)
    monkeypatch.setenv("WRO_WEB_USERS", "admin:secret1;yulia:secret2")
    monkeypatch.delenv("WRO_WEB_PASS", raising=False)
    a, y = {"auth": ("admin", "secret1")}, {"auth": ("yulia", "secret2")}
    with TestClient(app) as c:
        # F-008
        assert c.get("/api/listings?page=1e100", **a).status_code == 400
        assert c.get("/api/contacts?page=9999999999999999999999", **a).status_code == 400
        assert c.get("/api/listings?per_page=1e100", **a).status_code == 200
        # F-006
        n0 = db.query(AccessLog).count()
        assert c.get("/api/settings", **y).status_code == 403
        assert c.get("/api/listings", auth=("admin", "wrong")).status_code == 401
        assert c.get("/api/listings").status_code == 401            # без заголовка — не попытка
        # вход в браузере — это «/» (F-006, 03.11.2026); скрипты страницы — не попытки
        assert c.get("/", auth=("codex", "wrong")).status_code == 401
        assert c.get("/assets/index.js", auth=("codex", "wrong")).status_code == 401
        rows = db.query(AccessLog).order_by(AccessLog.id).all()[n0:]
        assert [(r.user, r.action, r.status) for r in rows] == [
            ("yulia", "denied", 403), ("?admin", "login_failed", 401), ("?codex", "login_failed", 401)]
        assert all("wrong" not in ((r.query or "") + (r.note or "")) for r in rows)
        # F-002
        l = db.query(Listing).filter(Listing.offer_type == "sale", Listing.yield_pct.isnot(None)).first()
        before = l.yield_pct
        assert c.post("/api/listings/%d/manual" % l.id, json={"condition": "to_renovate"}, **a).status_code == 200
        from app.settings_store import get_setting, set_setting
        set_setting(db, M.RESCORE_FLAG, "2026-11-03T05:00:00")   # таймер в тестах выключен
        M._rescore_now()
        db.expire_all()
        l = db.get(Listing, l.id)
        assert l.yield_reno_cost_pln > 0 and l.yield_pct < before
        assert not get_setting(db, M.RESCORE_FLAG)   # пересчитано — признак снят (F-002)
        # F-009
        l.characteristics_json = json.dumps({"is_ai_video_enabled": {"value": "1"}, "winda": {"label": "Winda", "value": "Tak"}})
        db.commit()
        keys = [x["key"] for x in c.get("/api/listings/%d" % l.id, **a).json()["characteristics"]]
        assert "is_ai_video_enabled" not in keys and "winda" in keys
        # F-007
        l.title_pl = "=1+1"
        db.commit()
        csv_text = c.get("/api/export?format=csv&per_page=200", **a).content.decode("utf-8-sig")
        assert "'=1+1" in csv_text
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(c.get("/api/export?format=xlsx", **a).content))
        cells = [cell for row in wb.active.iter_rows() for cell in row if cell.value == "=1+1"]
        assert cells and all(cell.data_type == "s" for cell in cells)


def test_admin_restart_refuses_during_run_and_for_viewer(clean_db, monkeypatch):
    """Выкатка без прав Windows: процесс выходит сам, server.ps1 поднимает новый.
    Не во время прогона и не для «просмотра»; сам выход в тесте подменён."""
    from app import main as M
    monkeypatch.setenv("WRO_WEB_USERS", "admin:secret1;yulia:secret2")
    monkeypatch.delenv("WRO_WEB_PASS", raising=False)
    exits = []
    monkeypatch.setattr(M, "_bg", lambda fn, *a: exits.append(fn))
    with TestClient(app) as c:
        assert c.post("/api/admin/restart", auth=("yulia", "secret2")).status_code == 403
        monkeypatch.setattr(M.scraper, "is_running", lambda: True)
        assert c.post("/api/admin/restart", auth=("admin", "secret1")).status_code == 409
        monkeypatch.setattr(M.scraper, "is_running", lambda: False)
        with M._busy_as(u"перерахунок"):
            assert c.post("/api/admin/restart", auth=("admin", "secret1")).status_code == 409
        r = c.post("/api/admin/restart", auth=("admin", "secret1"))
        assert r.status_code == 200 and r.json()["restarting"] is True and len(exits) == 1
        # F-010 Codex 03.11.2026: принятый перезапуск закрывает ворота — прогон, запрошенный
        # в эти 1,5 с, раньше принимался и обрывался выходом процесса
        assert c.post("/api/scrape?kind=sale", auth=("admin", "secret1")).status_code == 409
        try:
            M.scraper.run_scrape("sale", "all")       # повтор без сети, дома за квартирами
            assert False, "прогон начался при закрытых воротах"
        except RuntimeError:
            pass
        assert M.translate.translate_pending(clean_db, manual=True) in (u"сервер перезапускается",
                                                                        u"провайдер не настроен")
        died = []
        monkeypatch.setattr(M.os, "_exit", lambda code: died.append(code))
        monkeypatch.setattr(M.time, "sleep", lambda s: None)
        monkeypatch.setattr(M.scraper, "is_running", lambda: True)
        exits[0]()                                    # работа всё же идёт — выход отменён
        assert died == [] and not M.scraper.closing()
        monkeypatch.setattr(M.scraper, "is_running", lambda: False)
        assert c.post("/api/admin/restart", auth=("admin", "secret1")).status_code == 200
        exits[1]()
        assert died == [0]
    M._reopen_after_restart()                         # следующим тестам ворота нужны открытыми


def test_network_failed_run_is_retried_later(clean_db, monkeypatch):
    """02.11.2026 продажа в 11:00 и 17:00 упала с WinError 10061 и ждала следующего
    окна. Прогон без сети теперь повторяется через 30 мин, до трёх раз;
    за домами после такого прогона не идём."""
    from datetime import datetime
    from app import main as M
    from app.models import ScrapeRun
    db = clean_db
    calls, timers = [], []

    def fake_run(kind, sources):
        calls.append(kind)
        r = ScrapeRun(kind=kind, status="failed", message=u"otodom: [WinError 10061] No connection")
        db.add(r)
        db.commit()
        return r.id

    class T:
        def __init__(self, sec, fn):
            timers.append((sec, fn))
            self.daemon = False
            self.cancelled = False

        def start(self):
            pass

        def cancel(self):
            self.cancelled = True

    monkeypatch.setattr(M.scraper, "run_scrape", fake_run)
    monkeypatch.setattr(M.threading, "Timer", T)
    M._net_retries.clear()
    M._scrape_bg("sale", "all")
    assert calls == ["sale"] and len(timers) == 1 and timers[0][0] == M.NET_RETRY_S
    for _ in range(3):
        timers[-1][1]()                     # «прошло 30 минут»
    assert calls == ["sale"] * 4 and len(timers) == 3      # четвёртый сбой — повторов больше нет
    assert not M._net_retries and not M._net_timers and not M._net_due

    # F-014 Codex 06.11.2026: к сроку повтора идёт другой вид прогона — повтор ждёт, а не теряется
    del calls[:], timers[:]
    M._scrape_bg("sale", "all")
    monkeypatch.setattr(M.scraper, "is_running", lambda: True)
    timers[-1][1]()
    assert calls == ["sale"] and timers[-1][0] == M.NET_BUSY_S and M._net_retries == {"sale": 1}
    assert M._net_due["sale"]["why"] and len(M._net_timers) == 1
    monkeypatch.setattr(M.scraper, "is_running", lambda: False)

    # состояние сменилось между проверкой и стартом — тоже ждёт
    def busy(kind, sources):
        raise M.scraper.Busy(u"прогон уже идёт")
    monkeypatch.setattr(M.scraper, "run_scrape", busy)
    timers[-1][1]()
    assert timers[-1][0] == M.NET_BUSY_S and M._net_retries == {"sale": 1}
    monkeypatch.setattr(M.scraper, "run_scrape", fake_run)

    # чужой вид повторы не считает и не снимает; сбой считается как новая попытка, таймер один
    timers[-1][1]()
    assert calls == ["sale", "sale"] and M._net_retries == {"sale": 2} and len(M._net_timers) == 1

    # обычный успешный прогон того же вида отменяет ожидание, сработавший таймер — без запроса
    pending = timers[-1][1]

    def ok_run(kind, sources):
        r = ScrapeRun(kind=kind, status="done", message=u"")
        db.add(r)
        db.commit()
        return r.id
    monkeypatch.setattr(M.scraper, "run_scrape", ok_run)
    monkeypatch.setattr(M, "HOUSE_OF", {})
    M._scrape_bg("sale", "all")
    assert not M._net_retries and not M._net_timers and not M._net_due
    n = len(timers)
    pending()
    assert len(timers) == n

    # пауза отменяет ожидание
    monkeypatch.setattr(M.scraper, "run_scrape", fake_run)
    M._scrape_bg("rent", "all")
    monkeypatch.setattr(M.scraper, "paused_until", lambda db: datetime.utcnow())
    timers[-1][1]()
    assert not M._net_retries and not M._net_timers and not M._net_due

    # F-015 Codex 06.11.2026: колбэк задержался на проверке паузы, а обычный прогон того же вида в эту
    # же секунду прошёл и снял ожидание — лишнего обхода быть не должно
    from datetime import timedelta
    monkeypatch.setattr(M.scraper, "paused_until", lambda db: None)
    M._scrape_bg("sale", "all")
    n0 = len(calls)

    def concurrent_success(db):
        M._net_retry_done("sale")
        return None
    monkeypatch.setattr(M.scraper, "paused_until", concurrent_success)
    timers[-1][1]()
    assert len(calls) == n0
    # успех уже в базе, а снять ожидание прогон ещё не успел — повтор видит его и не стартует
    monkeypatch.setattr(M.scraper, "paused_until", lambda db: None)
    M._scrape_bg("sale", "all")
    db.add(ScrapeRun(kind="sale", status="done", started_at=datetime.utcnow() + timedelta(seconds=1)))
    db.commit()
    timers[-1][1]()
    assert len(calls) == n0 + 1 and not M._net_retries and not M._net_timers


def test_backup_is_checked_and_mirrored_empty_files_do_not_push_out_good_ones(clean_db, monkeypatch):
    """09.12.2026: с 06.12 база не читалась (файловая система C:), а неудачные копии 07–09.12
    оставили пустые файлы — следующая удачная копия по правилу «три последних» удалила бы все
    хорошие. И health три дня отвечал ok. Теперь копия проверяется, огрызков нет, вторая копия —
    на другом диске, беда видна в /api/health."""
    import sqlite3
    from datetime import datetime
    from app import main as M
    import os
    import shutil
    from pathlib import Path
    from app.settings_store import set_setting
    tmp_path = Path(os.environ["WRO_DATA"]) / "backup-test"      # общая папка pytest здесь без прав
    shutil.rmtree(str(tmp_path), ignore_errors=True)
    data = tmp_path / "data"
    (data / "backup").mkdir(parents=True)
    monkeypatch.setattr(M, "DATA_DIR", data)
    for day in ("2026-12-04", "2026-12-05", "2026-12-06"):          # три хорошие старые копии
        c = sqlite3.connect(str(data / "backup" / ("wro-%s.db" % day)))
        c.execute("create table t(x)")
        c.commit()
        c.close()                                                   # открытый файл Windows не удалит
    for day in ("2026-12-07", "2026-12-08"):                        # огрызки неудачных
        (data / "backup" / ("wro-%s.db" % day)).write_bytes(b"")
    set_setting(clean_db, "backup_mirror_dir", str(tmp_path / "mirror"))
    M._backup_state.update(ok=None, error=None, mirror_ok=None, mirror_error=None, bad_old=[])
    M._backup_db()
    names = sorted(p.name for p in (data / "backup").glob("wro-*.db"))
    today = "wro-%s.db" % datetime.now(M.KYIV).strftime("%Y-%m-%d")
    assert today in names and len(names) == 3 and "wro-2026-12-07.db" not in names
    assert M._quick_check(data / "backup" / today) == "ok"
    assert M._backup_state["ok"] is True and M._backup_state["mirror_ok"] is True
    assert [p.name for p in (tmp_path / "mirror").glob("wro-*.db")] == [today]

    # копия не прошла проверку — её нет, старые на месте, health это видит
    (data / "backup" / today).unlink()
    before = sorted(p.name for p in (data / "backup").glob("wro-*.db"))
    monkeypatch.setattr(M, "_quick_check", lambda p: "database disk image is malformed")
    M._backup_db()
    assert sorted(p.name for p in (data / "backup").glob("wro-*.db")) == before
    assert M._backup_state["ok"] is False and "malformed" in M._backup_state["error"]
    with TestClient(app) as c:
        h = c.get("/api/health").json()
        assert h["ok"] is True and h["healthy"] is False and h["backup"]["ok"] is False
    M._backup_state.update(ok=None, error=None)


def test_night_status_for_codex(clean_db, monkeypatch):
    """Решение владельца 09.12.2026: Codex проверяет всё сам каждую ночь в 03:00. Сервер в 02:55 кладёт ему
    сводку — база (quick_check), копии, прогоны за сутки, перевод — без текстов объявлений и контактов."""
    import os
    import shutil
    from pathlib import Path
    from app import main as M, night_status
    from app.models import ScrapeRun
    root = Path(os.environ["WRO_DATA"]) / "exchange-test"
    shutil.rmtree(str(root), ignore_errors=True)
    (root / "wroclaw-analyzer").mkdir(parents=True)
    monkeypatch.setenv("AI_EXCHANGE_ROOT", str(root))
    clean_db.add(ScrapeRun(kind="sale", status="failed", message=u"otodom: database disk image is malformed"))
    clean_db.commit()
    M._night_status()
    body = (root / "wroclaw-analyzer" / "from-claude" / "STATUS.md").read_text(encoding="utf-8")
    assert "quick_check" in body and "**ok**" in body and "failed" in body and "malformed" in body
    assert len(list((root / "wroclaw-analyzer" / "from-claude" / "status").glob("STATUS-*.md"))) == 1
    monkeypatch.setenv("AI_EXCHANGE_ROOT", str(root / "нет такой"))
    assert night_status.write(clean_db, {}) is None                 # нет обменной папки — тихо ничего
