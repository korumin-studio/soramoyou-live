# SORAMOYOU LIVE — いまの天気フィード / current weather feed

VRChat ワールドの天候パック「空模様 SORAMOYOU」（KORUMIN STUDIO）が読み込む、日本各地の「いまの天気」データです。
約10分ごとに GitHub Actions が気象庁の公開データから作り直し、GitHub Pages に置きます（GitHub の混み具合で遅れることがあります）。

- データ：https://korumin-studio.github.io/soramoyou-live/v1/now.json
- 場所の一覧：`v1/locations.json`（都道府県庁所在地47か所＋人気の場所）
- 見た目で確認：https://korumin-studio.github.io/soramoyou-live/ （表）

`*.github.io` は VRChat の「信頼済み URL」なので、ワールドに来た人が「Allow Untrusted URLs」をオンにしなくても読み込めます。

## もとにしているデータ

| 項目 | 気象庁のデータ | 使い方 |
|---|---|---|
| 雨・雪の強さ | 高解像度降水ナウキャスト（実況の1枚だけ。予報のコマは使わない） | その地点のまわり約1.5 kmの最大の強さ（mm/h） |
| 雷 | 雷ナウキャスト（実況の1枚だけ） | まわり約8 kmの活動度 0〜4 |
| 雨か雪か | アメダスの気温・湿度 | 雨雪判別（湿度で変わる境目の気温） |
| 風 | アメダス | 10分間の平均風速と風向 |
| 視程・霧 | アメダス（視程のある地点）／なければ湿度などから推定 | |
| 雲 | 気象衛星ひまわりの赤外画像＋日中はアメダスの日照 | 0〜1 の目安 |

観測と実況（解析）だけを使っています。**予報や警報ではありません。**

## 形式（v1）

```json
{
  "format": "soramoyou-live/1",
  "time": "2026-12-03T00:20:00+09:00",
  "unix": 1796224800,
  "credit": "出典：気象庁ホームページ …を加工して作成 …",
  "locations": {
    "tokyo": {
      "ja": "東京", "en": "Tokyo",
      "weather": "clear", "preset": 0,
      "rain": 0.0, "type": "none", "thunder": 0,
      "cloud": 0.0, "fog": 0.0, "vis": 20000, "visMeasured": true,
      "wind": 1.4, "windFrom": 0.0, "calm": false,
      "temp": 13.6, "humidity": 71, "sunAlt": -74.8,
      "station": "44132", "rainSource": "radar"
    }
  }
}
```

- `weather`：clear / partly / cloudy / drizzle / rain / downpour / thunderstorm / thunder / fog / snow / sleet / blizzard
- `type`：none / rain / sleet / snow、`rain` は水に換算した降水の強さ（mm/h）
- `windFrom`：風が吹いてくる方角（北 0°、東 90°）
- `preset`：SORAMOYOU の標準プリセット番号の目安（0 晴れ … 9 吹雪）

形式を変えるときは `v2/` を新しく作り、`v1/` は残します。

## 出典の表示

気象庁のデータは「公共データ利用規約（第1.0版）」で、商用でも使えます。このデータを使うワールドでは、次のように表示してください（SORAMOYOU のパネルには表示済み）。

> 気象庁のデータを加工して作成（SORAMOYOU LIVE / KORUMIN STUDIO）

加工したデータなので、気象庁が作ったもののように見せないでください。

## 自分で配信する（任意）

1. このリポジトリを自分のアカウントにフォーク（公開リポジトリ）
2. Settings → Pages → Source を「GitHub Actions」に
3. Settings → Environments で `pacing` という環境を作り、Wait timer を 9 分に（約10分の間隔をつくります。作らなくても動きますが、そのときは待つあいだランナーを使います）
4. Actions タブで workflow を有効にし、`feed` を一度手動で実行。あとは毎回、終わりに次の回を自分で起こします（GitHub の cron は新しいリポジトリで動かないことがあるため、この形にしています）。`keepalive` は、GitHub の cron が動いたときに、切れたつなぎを起こし直す見張り役です
5. ワールドの「Sora Live Weather」の Feed Url を `https://<あなたの名前>.github.io/<リポジトリ名>/v1/now.json` に

場所を足すときは `feed/locations.json` に追記します（SORAMOYOU のパネルの地名表示は同梱の一覧の分だけです）。

## 止める・再開する

- **止める**：Actions タブ → `feed` → 「…」→ Disable workflow（または `gh workflow disable feed.yml -R <あなたの名前>/<リポジトリ名>`）。いま動いている回が終わったところ（最長10分ほど）でつなぎが切れます。見張り役は、手で無効にしたワークフローを有効に戻しません。回をキャンセルするだけでは止まりません
- **見張り役も止める**：`keepalive` も同じように無効にします
- **すべてを一度に止める**：Settings → Actions → General →「Disable actions」。ワークフローの中からは元に戻せません
- 止めても、最後に作ったデータは Pages に残ります。SORAMOYOU は3時間より古いデータを使わず、最初の天気に戻ります
- **再開**：無効にしたものを有効に戻し（Actions ごと止めたときは Actions も）、`feed` を一度手動で実行します

---

# English

The current weather of places in Japan for VRChat worlds, rebuilt about every 10 minutes by GitHub Actions from Japan Meteorological Agency open data and published on GitHub Pages (a VRChat trusted URL: visitors need no setting). Observations and analyses only — **not a forecast or a warning**.

Credit: "Weather data processed from Japan Meteorological Agency open data (SORAMOYOU LIVE / KORUMIN STUDIO)". Do not present the processed data as if JMA made it.

Stop: disable the `feed` workflow. The chain ends when the running run finishes (about 10 minutes at most), and the `keepalive` watchdog never re-enables a workflow disabled by hand; disable `keepalive` too to turn the watchdog off. To stop everything at once: Settings → Actions → General → Disable actions. Start again: enable it and run `feed` once by hand.

Code: MIT License (see LICENSE).
