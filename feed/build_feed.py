#!/usr/bin/env python3
"""SORAMOYOU LIVE - current weather feed for VRChat worlds (KORUMIN STUDIO).

Builds <out>/v1/now.json from Japan Meteorological Agency (JMA) open data:
  - AMeDAS observations (temperature, humidity, wind, sunshine, visibility, rain gauge)
  - High-resolution precipitation nowcast, analysis frame only (radar rain at the exact spot)
  - Thunder nowcast, analysis frame only (activity level 1-4 around the spot)
  - Himawari infrared (cloud estimate, day and night)
Only observations and analyses are used. Nothing here is a forecast.

usage: python build_feed.py --out site [--debug]
"""
import argparse
import concurrent.futures
import datetime
import html
import io
import json
import math
import os
import sys
import time
import urllib.error
import urllib.request

from PIL import Image

JMA = "https://www.jma.go.jp/bosai"
UA = "soramoyou-live-feed/1.0"
JST = datetime.timezone(datetime.timedelta(hours=9))
HERE = os.path.dirname(os.path.abspath(__file__))

FORMAT = "soramoyou-live/1"
CREDIT_JA = ("出典：気象庁ホームページ（https://www.jma.go.jp/bosai/）の「アメダス」「高解像度降水ナウキャスト」「雷ナウキャスト」"
             "「気象衛星ひまわり」を KORUMIN STUDIO が加工して作成。観測にもとづく今の様子で、予報や警報ではありません。")
CREDIT_EN = ("Source: Japan Meteorological Agency website (https://www.jma.go.jp/bosai/): AMeDAS, precipitation and thunder "
             "nowcast analyses, Himawari. Processed by KORUMIN STUDIO (not made by JMA). Current conditions only - not a forecast or warning.")

# JMA nowcast colours -> representative mm/h (class mid points)
RAIN_PALETTE = [((242, 242, 255), 0.5), ((160, 210, 255), 3.0), ((33, 140, 255), 7.5), ((0, 65, 255), 15.0),
                ((250, 245, 0), 25.0), ((255, 153, 0), 40.0), ((255, 40, 0), 65.0), ((180, 0, 104), 90.0)]
THUNDER_PALETTE = [((250, 245, 0), 1), ((255, 153, 0), 2), ((255, 40, 0), 3), ((180, 0, 104), 4)]

RAIN_Z = 8        # the precipitation tiles exist at even zoom levels only (z8 = about 0.5 km / px)
THUNDER_Z = 6     # about 2 km / px
SAT_Z = 5         # about 4 km / px
STATION_MAX_KM = 40.0

warnings = []


def warn(msg):
    warnings.append(msg)
    print("warning:", msg, file=sys.stderr)


# ---------------------------------------------------------------- network
class NotFound(Exception):
    pass


def fetch(url, tries=3, timeout=25):
    last = None
    for k in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise NotFound(url) from e
            last = e
        except Exception as e:  # noqa: BLE001 - network errors of every kind are retried
            last = e
        time.sleep(1.5 * (k + 1))
    raise RuntimeError(f"{url}: {last}")


def fetch_json(url):
    return json.loads(fetch(url).decode("utf-8"))


# ---------------------------------------------------------------- geometry
def km_between(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 6371.0 * 2 * math.asin(math.sqrt(min(1.0, a)))


def global_px(lat, lon, z):
    n = 256 * (2 ** z)
    x = (lon + 180.0) / 360.0 * n
    phi = math.radians(lat)
    y = (1 - math.log(math.tan(phi) + 1 / math.cos(phi)) / math.pi) / 2 * n
    return x, y


def sun_altitude(lat, lon, when_utc):
    """Solar elevation in degrees (NOAA approximation, good to a fraction of a degree)."""
    doy = when_utc.timetuple().tm_yday
    hour = when_utc.hour + when_utc.minute / 60 + when_utc.second / 3600
    g = 2 * math.pi / 365 * (doy - 1 + (hour - 12) / 24)
    decl = (0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g) - 0.006758 * math.cos(2 * g)
            + 0.000907 * math.sin(2 * g) - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g))
    eqt = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g)
                    - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g))
    tst = hour * 60 + eqt + 4 * lon
    ha = math.radians(tst / 4 - 180)
    la = math.radians(lat)
    cz = math.sin(la) * math.sin(decl) + math.cos(la) * math.cos(decl) * math.cos(ha)
    return math.degrees(math.asin(max(-1.0, min(1.0, cz))))


def smoothstep(e0, e1, x):
    t = max(0.0, min(1.0, (x - e0) / (e1 - e0)))
    return t * t * (3 - 2 * t)


# ---------------------------------------------------------------- tiles
class TileLayer:
    """Slippy-map tiles of one JMA product at one zoom.
    empty_on_404: the product leaves out tiles with nothing in them (thunder), so 404 = empty."""

    EMPTY = "empty"

    def __init__(self, name, url_fmt, z, mode, empty_on_404=False):
        self.name, self.url_fmt, self.z, self.mode = name, url_fmt, z, mode
        self.empty_on_404 = empty_on_404
        self.cache = {}
        self.ok = 0
        self.empty = 0
        self.failed = 0

    def _load(self, key):
        tx, ty = key
        try:
            raw = fetch(self.url_fmt.format(z=self.z, x=tx, y=ty), tries=2)
            return Image.open(io.BytesIO(raw)).convert(self.mode)
        except NotFound:
            if self.empty_on_404:
                return TileLayer.EMPTY
            warn(f"{self.name} tile {self.z}/{tx}/{ty}: 404")
            return None
        except Exception as e:  # noqa: BLE001
            warn(f"{self.name} tile {self.z}/{tx}/{ty}: {e}")
            return None

    def _keys(self, lat, lon, radius_px):
        gx, gy = global_px(lat, lon, self.z)
        r = int(math.ceil(radius_px))
        out = []
        for dy in range(-r, r + 1):
            for dx in range(-r, r + 1):
                if dx * dx + dy * dy > radius_px * radius_px + 0.01:
                    continue
                px, py = int(gx) + dx, int(gy) + dy
                out.append((px, py))
        return out

    def prefetch(self, points, radius_px, workers=4):
        need = set()
        for lat, lon in points:
            for px, py in self._keys(lat, lon, radius_px):
                need.add((px // 256, py // 256))
        need = [k for k in need if k not in self.cache]
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            for key, im in zip(need, ex.map(self._load, need)):
                self.cache[key] = im
                if im is None:
                    self.failed += 1
                elif im is TileLayer.EMPTY:
                    self.empty += 1
                else:
                    self.ok += 1

    def tile(self, tx, ty):
        key = (tx, ty)
        if key not in self.cache:
            im = self._load(key)
            self.cache[key] = im
            if im is None:
                self.failed += 1
            elif im is TileLayer.EMPTY:
                self.empty += 1
            else:
                self.ok += 1
        return self.cache[key]

    def pixels(self, lat, lon, radius_px):
        """Pixels within radius_px of the point. None when a needed tile could not be read."""
        out = []
        for px, py in self._keys(lat, lon, radius_px):
            im = self.tile(px // 256, py // 256)
            if im is None:
                return None
            if im is TileLayer.EMPTY:
                out.append((0, 0, 0, 0) if self.mode == "RGBA" else 0)
            else:
                out.append(im.getpixel((px % 256, py % 256)))
        return out


def classify(rgba, palette, tol=60):
    if rgba[3] < 128:
        return None
    best, bd = None, 1e9
    for col, val in palette:
        d = (rgba[0] - col[0]) ** 2 + (rgba[1] - col[1]) ** 2 + (rgba[2] - col[2]) ** 2
        if d < bd:
            best, bd = val, d
    return best if bd <= tol * tol else None


def latest_analysis(times_url):
    """Newest frame whose basetime == validtime (the observation analysis, not a forecast)."""
    frames = fetch_json(times_url)
    a = sorted(f["basetime"] for f in frames if f["basetime"] == f["validtime"])
    if not a:
        raise RuntimeError("no analysis frame in " + times_url)
    return a[-1]


def utc_stamp_to_jst(s):
    d = datetime.datetime.strptime(s, "%Y%m%d%H%M%S").replace(tzinfo=datetime.timezone.utc)
    return d.astimezone(JST)


# ---------------------------------------------------------------- AMeDAS
def deg(v):
    return v[0] + v[1] / 60.0


def obs_value(ob, key):
    v = ob.get(key)
    if not v or v[0] is None:
        return None
    if len(v) > 1 and v[1] not in (0, None):   # quality flag: 0 = normal
        return None
    return v[0]


class Amedas:
    def __init__(self):
        lt = fetch(f"{JMA}/amedas/data/latest_time.txt").decode().strip()
        self.time = datetime.datetime.fromisoformat(lt).astimezone(JST)
        stamp = self.time.strftime("%Y%m%d%H%M%S")
        self.obs = fetch_json(f"{JMA}/amedas/data/map/{stamp}.json")
        self.table = fetch_json(f"{JMA}/amedas/const/amedastable.json")
        self.pos = {sid: (deg(s["lat"]), deg(s["lon"]), s.get("alt", 0)) for sid, s in self.table.items()}

    def nearest(self, lat, lon, key, max_km=STATION_MAX_KM, prefer=None):
        if prefer and prefer in self.obs and obs_value(self.obs[prefer], key) is not None:
            p = self.pos[prefer]
            return prefer, obs_value(self.obs[prefer], key), km_between(lat, lon, p[0], p[1])
        best = (None, None, 1e9)
        for sid, ob in self.obs.items():
            val = obs_value(ob, key)
            if val is None or sid not in self.pos:
                continue
            p = self.pos[sid]
            d = km_between(lat, lon, p[0], p[1])
            if d < best[2]:
                best = (sid, val, d)
        return best if best[2] <= max_km else (None, None, best[2])


# ---------------------------------------------------------------- physics of the summary
def snow_line(rh):
    """Air temperature (C) where rain and snow are equally likely, for a relative humidity (%)."""
    rh = max(40.0, min(100.0, rh))
    return 1.6 + 0.09 * (100.0 - rh)


def estimate_visibility(rh, wind, rate, ptype):
    if rate > 0:
        if ptype == "snow":
            v = 6000.0 / (1.0 + 1.2 * rate)
            if wind >= 10:
                v = min(v, 400.0)
            return max(150.0, v)
        if ptype == "sleet":
            return max(500.0, 9000.0 / (1.0 + rate))
        return max(800.0, 20000.0 / (1.0 + 0.8 * rate))
    if rh >= 99 and wind < 2.0:
        return 600.0
    if rh >= 97:
        return 2000.0
    if rh >= 94:
        return 6000.0
    return 20000.0


def build(out_dir, debug=False):
    t0 = time.time()
    am = Amedas()
    obs_time = am.time
    obs_utc = obs_time.astimezone(datetime.timezone.utc)

    radar_time = thunder_time = sat_time = None
    rain_layer = thunder_layer = sat_layer = None
    try:
        b = latest_analysis(f"{JMA}/jmatile/data/nowc/targetTimes_N1.json")
        radar_time = utc_stamp_to_jst(b)
        rain_layer = TileLayer("radar", f"{JMA}/jmatile/data/nowc/{b}/none/{b}/surf/hrpns/{{z}}/{{x}}/{{y}}.png", RAIN_Z, "RGBA")
    except Exception as e:  # noqa: BLE001
        warn(f"radar index: {e}")
    try:
        b = latest_analysis(f"{JMA}/jmatile/data/nowc/targetTimes_N3.json")
        thunder_time = utc_stamp_to_jst(b)
        thunder_layer = TileLayer("thunder", f"{JMA}/jmatile/data/nowc/{b}/none/{b}/surf/thns/{{z}}/{{x}}/{{y}}.png", THUNDER_Z, "RGBA",
                                  empty_on_404=True)
    except Exception as e:  # noqa: BLE001
        warn(f"thunder index: {e}")
    try:
        frames = fetch_json(f"{JMA}/himawari/data/satimg/targetTimes_jp.json")
        f = frames[-1]
        sat_time = utc_stamp_to_jst(f["basetime"])
        sat_layer = TileLayer("himawari", f"{JMA}/himawari/data/satimg/{f['basetime']}/jp/{f['validtime']}/B13/TBB/{{z}}/{{x}}/{{y}}.jpg", SAT_Z, "L")
    except Exception as e:  # noqa: BLE001
        warn(f"himawari index: {e}")

    with open(os.path.join(HERE, "locations.json"), encoding="utf-8") as fh:
        locations = json.load(fh)
    pts = [(l["lat"], l["lon"]) for l in locations]
    if rain_layer is not None:
        rain_layer.prefetch(pts, 1.0)
    if thunder_layer is not None:
        thunder_layer.prefetch(pts, 4.0)
    if sat_layer is not None:
        sat_layer.prefetch(pts, 1.0)

    result = {}
    rows = []
    for loc in locations:
        lat, lon = loc["lat"], loc["lon"]
        pref = loc.get("station")
        st_t, temp, _ = am.nearest(lat, lon, "temp", prefer=pref)
        _, rh, _ = am.nearest(lat, lon, "humidity", prefer=pref)
        st_w, wind, _ = am.nearest(lat, lon, "wind", prefer=pref)
        _, wdir, _ = am.nearest(lat, lon, "windDirection", prefer=st_w)
        _, sun10, _ = am.nearest(lat, lon, "sun10m", max_km=30.0, prefer=pref)
        _, vis_obs, _ = am.nearest(lat, lon, "visibility", max_km=30.0, prefer=pref)
        _, gauge10, _ = am.nearest(lat, lon, "precipitation10m", max_km=15.0, prefer=pref)
        if temp is None:
            warn(f"{loc['id']}: no temperature station")
            continue
        rh = 70.0 if rh is None else float(rh)
        wind = 0.0 if wind is None else float(wind)
        wdir = 0 if wdir is None else int(wdir)

        # rain at the spot: radar analysis (3x3 px), the rain gauge as a fallback
        rate = None
        if rain_layer is not None:
            px = rain_layer.pixels(lat, lon, 1.0)
            if px is not None:
                vals = [classify(p, RAIN_PALETTE) for p in px]
                rate = max([v for v in vals if v is not None], default=0.0)
        rate_src = "radar"
        if rate is None:
            rate = 0.0 if gauge10 is None else float(gauge10) * 6.0
            rate_src = "gauge"

        # thunder within about 8 km
        thunder = 0
        if thunder_layer is not None:
            px = thunder_layer.pixels(lat, lon, 4.0)
            if px is not None:
                thunder = max([v for v in (classify(p, THUNDER_PALETTE) for p in px) if v is not None], default=0)

        # precipitation type from temperature and humidity
        ptype = "none"
        if rate > 0:
            sl = snow_line(rh)
            if temp <= sl - 0.7:
                ptype = "snow"
            elif temp < sl + 0.7:
                ptype = "sleet"
            else:
                ptype = "rain"

        # visibility and fog
        vis_measured = vis_obs is not None
        vis = float(vis_obs) if vis_measured else estimate_visibility(rh, wind, rate, ptype)
        fog = smoothstep(5000.0, 300.0, vis)

        # clouds: infrared colder than the clear-sky ground means cloud; daytime sunshine refines it
        cloud = None
        sun_alt = sun_altitude(lat, lon, obs_utc)
        if sat_layer is not None:
            px = sat_layer.pixels(lat, lon, 1.0)
            if px is not None:
                gray = sum(px) / len(px)
                clear_gray = 72.0 - 1.95 * temp
                cloud = smoothstep(14.0, 50.0, gray - clear_gray)
        if sun10 is not None and sun_alt > 8.0:
            frac = max(0.0, min(1.0, sun10 / 10.0))
            if cloud is None:
                cloud = 1.0 - frac
            elif frac >= 0.8:
                cloud = min(cloud, 0.4)
            elif frac <= 0.2:
                cloud = max(cloud, 0.75)
        if rate > 0:
            cloud = max(cloud if cloud is not None else 0.0, 0.92)

        hour = obs_time.hour
        if ptype in ("snow", "sleet"):
            if wind >= 8.0 or (rate >= 2.0 and wind >= 6.0):
                weather, preset = "blizzard", 9
            elif ptype == "sleet" or temp > -1.0:
                weather, preset = ("sleet" if ptype == "sleet" else "snow"), 8
            else:
                weather, preset = "snow", 7
        elif ptype == "rain":
            if thunder >= 2:
                weather, preset = "thunderstorm", 4
            elif rate >= 20.0:
                weather, preset = "downpour", 3
            elif rate >= 2.5:
                weather, preset = "rain", 2
            else:
                weather, preset = "drizzle", 1
        elif vis < 1000.0:
            weather, preset = "fog", (5 if 5 <= hour < 10 else 6)
        elif thunder >= 2:
            weather, preset = "thunder", 0
        elif cloud is not None and cloud >= 0.75:
            weather, preset = "cloudy", 0
        elif cloud is not None and cloud >= 0.35:
            weather, preset = "partly", 0
        else:
            weather, preset = "clear", 0

        entry = {
            "ja": loc["ja"], "en": loc["en"],
            "weather": weather, "preset": preset,
            "rain": round(rate, 1), "type": ptype, "thunder": int(thunder),
            "cloud": None if cloud is None else round(cloud, 2),
            "fog": round(fog, 2), "vis": int(round(vis)), "visMeasured": vis_measured,
            "wind": round(wind, 1), "windFrom": round((wdir % 16) * 22.5, 1) if wdir > 0 else 0.0, "calm": wdir == 0,
            "temp": round(float(temp), 1), "humidity": int(round(rh)),
            "sunAlt": round(sun_alt, 1),
            "station": st_t, "rainSource": rate_src,
        }
        result[loc["id"]] = entry
        rows.append((loc, entry))

    built = datetime.datetime.now(JST).replace(microsecond=0)
    doc = {
        "format": FORMAT,
        "time": obs_time.isoformat(),
        "unix": int(obs_utc.timestamp()),
        "built": built.isoformat(),
        "radarTime": radar_time.isoformat() if radar_time else None,
        "thunderTime": thunder_time.isoformat() if thunder_time else None,
        "satelliteTime": sat_time.isoformat() if sat_time else None,
        "credit": CREDIT_JA,
        "creditEn": CREDIT_EN,
        "locations": result,
    }
    os.makedirs(os.path.join(out_dir, "v1"), exist_ok=True)
    with open(os.path.join(out_dir, "v1", "now.json"), "w", encoding="utf-8") as fh:
        json.dump(doc, fh, ensure_ascii=False, separators=(",", ":"))
    with open(os.path.join(out_dir, "v1", "locations.json"), "w", encoding="utf-8") as fh:
        json.dump([{"id": l["id"], "ja": l["ja"], "en": l["en"], "lat": l["lat"], "lon": l["lon"]} for l in locations],
                  fh, ensure_ascii=False, indent=1)
    write_index(out_dir, doc, rows)
    stats = {k.name: f"ok {k.ok} empty {k.empty} failed {k.failed}" for k in (rain_layer, thunder_layer, sat_layer) if k is not None}
    print(f"built {len(result)} locations, obs {obs_time.isoformat()}, tiles {stats}, {time.time() - t0:.1f}s")
    if debug:
        for loc, e in rows:
            print(f"{loc['id']:12s} {e['weather']:12s} p{e['preset']} rain {e['rain']:5.1f} {e['type']:5s} th{e['thunder']} "
                  f"cloud {e['cloud']} vis {e['vis']:6d}{'*' if e['visMeasured'] else ' '} wind {e['wind']:4.1f}@{e['windFrom']:5.1f} "
                  f"T {e['temp']:5.1f} RH {e['humidity']:3d} sun {e['sunAlt']:5.1f} st {e['station']}")
    return doc


WEATHER_JA = {"clear": "晴れ", "partly": "晴れ時々くもり", "cloudy": "くもり", "drizzle": "小雨", "rain": "雨",
              "downpour": "強い雨", "thunderstorm": "雷雨", "thunder": "雷", "fog": "霧", "snow": "雪",
              "sleet": "みぞれ", "blizzard": "ふぶき"}


def write_index(out_dir, doc, rows):
    tr = []
    for loc, e in rows:
        tr.append(
            "<tr><td>{id}</td><td>{ja}</td><td>{w}</td><td>{rain}</td><td>{th}</td><td>{cl}</td><td>{vis}</td>"
            "<td>{wind} m/s</td><td>{t} ℃</td><td>{rh}%</td></tr>".format(
                id=html.escape(loc["id"]), ja=html.escape(e["ja"]), w=WEATHER_JA.get(e["weather"], e["weather"]),
                rain=e["rain"], th=e["thunder"], cl="-" if e["cloud"] is None else e["cloud"],
                vis=e["vis"], wind=e["wind"], t=e["temp"], rh=e["humidity"]))
    page = f"""<!doctype html>
<html lang="ja"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>SORAMOYOU LIVE - いまの天気フィード</title>
<style>body{{font-family:system-ui,sans-serif;margin:2rem auto;max-width:960px;padding:0 1rem;color:#1d2430}}
table{{border-collapse:collapse;width:100%;font-size:14px}}td,th{{border-bottom:1px solid #dde2ea;padding:4px 6px;text-align:left}}
code{{background:#eef1f6;padding:1px 4px;border-radius:4px}}small{{color:#5b6576}}</style></head><body>
<h1>SORAMOYOU LIVE</h1>
<p>VRChat ワールド用の「いまの天気」データです（KORUMIN STUDIO の天候パック 空模様 SORAMOYOU が読み込みます）。
10分ごとに更新。データ：<code>v1/now.json</code></p>
<p>観測 {html.escape(doc['time'])}　／　作成 {html.escape(doc['built'])}</p>
<p><small>{html.escape(doc['credit'])}<br>{html.escape(doc['creditEn'])}</small></p>
<table><tr><th>id</th><th>場所</th><th>天気</th><th>雨 mm/h</th><th>雷</th><th>雲</th><th>視程 m</th><th>風</th><th>気温</th><th>湿度</th></tr>
{''.join(tr)}
</table></body></html>
"""
    with open(os.path.join(out_dir, "index.html"), "w", encoding="utf-8") as fh:
        fh.write(page)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="site")
    ap.add_argument("--debug", action="store_true")
    args = ap.parse_args()
    try:
        build(args.out, args.debug)
    except Exception as e:  # noqa: BLE001
        print("FAILED:", e, file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
