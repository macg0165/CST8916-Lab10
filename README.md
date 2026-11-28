# Assignment 2 · ShopStream promotion analytics

**CST8916 · Remote Data and Real-time Applications · Fall 2026**

This app simulates a store with an insights dashboard powered by Azure Stream Analytics.  The app runs on Azure App Service and events are processed through Azure Event Hubs.

| | |
| --- | --- |
| **Video demonstration** ||
| **Job query** | [`analytics.sql`](analytics.sql) |

## 1. Architecture

```mermaid
flowchart LR
    Store["Store"] --> Flask["Flask /track"]
    Flask --> Hub[["Event hub: clickstream"]]
    Hub -- "consumer group: $Default" --> Consumer["Flask consumer"]
    Hub -- "consumer group: streamanalytics" --> Job["Stream Analytics job"]
    Job -- "output alias: clickstreamtraffic" --> Traffic[("traffic/{date}/{time}")]
    Job -- "output alias: clickstreamalerts" --> Alerts[("alerts/{date}/{time}")]
    Consumer -- "/api/events" --> Dash["/dashboard"]
    Traffic -- "/api/stream-analytics" --> Dash
    Alerts -- "/api/stream-analytics" --> Dash
```

| Component | Name | Role |
| --- | --- | --- |
| Event hub | `clickstream` (namespace `shopstream-assignment2`, Standard tier) | Receives every store event from the Flask producer. |
| Consumer group (Flask) | `$Default` | Read by the Flask consumer thread for the recent-event feed. |
| Consumer group (Stream Analytics) | `streamanalytics` | Read by the Stream Analytics input, independently of Flask. |
| Stream Analytics job | `clickstream-analytics` | Calculates device traffic and spike alerts. |
| Output: traffic | `clickstreamtraffic` → container `clickstreamanalytics`, path `traffic/{date}/{time}` | Event counts per device in 10-second windows. |
| Output: alerts | `clickstreamalerts` → container `clickstreamanalytics`, path `alerts/{date}/{time}` | Product-click spike alerts. |
| Dashboard data sources | `/api/events` and `/api/stream-analytics` | The Event Hubs consumer's buffer, and the two blob paths. |

A store action reaches the dashboard by two paths. The Flask consumer reads it from `clickstream` for the recent-event feed. Stream Analytics reads the same event through its own consumer group and writes its results to Blob Storage, which Flask reads for the two analytics views. Each consumer group keeps its own read position, so both readers receive every event without interfering with each other. The namespace is on the Standard tier, which allows the extra consumer group, so no second hub is needed.

## 2. Design decisions

### 2.1 Event enrichment

The events are enriched with additional fields for `deviceType`, `os` and `browser`. The server works them out from the request's `User-Agent` header:

1. `POST /track` in [`app.py`](app.py) passes the `User-Agent` header to `normalize_event()`.
2. `client_info()` in [`shop.py`](shop.py) classifies it with the [`user-agents`](https://pypi.org/project/user-agents/) library.
3. `normalize_event()` adds the three fields to every event before the event-type checks. Checkout and purchase events get them too.

| Field | Values |
| --- | --- |
| `deviceType` | `desktop`, `phone`, `tablet`, `unknown` |
| `browser` | `Chrome`, `Edge`, `Firefox`, `Safari`, `Mobile Safari`, `Chrome Mobile`, `Chrome Mobile iOS`, `Firefox Mobile`, `Samsung Internet`, `Opera`, … or `unknown` |
| `os` | `Windows`, `Mac OS X`, `Linux`, `Chrome OS`, `iOS`, `Android`, … or `unknown` |

**Why on the server:**
- The browser already sends a `User-Agent` header with every request, so `store.js` and the event payload don't change.
- Every event type is classified the same way, in one place.
- A client can't set these fields itself.

**Why a library:** user-agent strings copy each other. Edge's contains "Chrome", Chrome's contains "Safari", and Android's contains "Linux". A maintained parser handles that, and it also detects tablets.

**Fallback:** if the header is missing or can't be classified, the field is `unknown`. The library's own fallback value, `Other`, is converted to `unknown`.

**Limitations:**
- A user agent can be faked, and browser device emulation changes it on purpose, which is useful for testing.
- iPads on iPadOS 13 or later send a Mac user agent by default, so they're classified as `desktop`.

### 2.2 Window choices

**Device traffic: `TumblingWindow(second, 10)`, grouped by `deviceType`.** The question asks for fixed, non-overlapping 10-second intervals. A tumbling window puts each event in exactly one window, so adding up the windows gives the true total. A device with no events in a window produces no row. `System.Timestamp()` gives the UTC window end: a row ending at 09:00:10 covers events after 09:00:00, up to and including 09:00:10.

**Spike alerts: `SlidingWindow(second, 10)`, with no device grouping.** An alert must fire for three product clicks within *any* 10 seconds, including bursts that cross a fixed reporting boundary. A tumbling window only checks fixed blocks, so it misses a burst that is split across two of them. A sliding window has no fixed boundaries. It is re-evaluated whenever a click enters it (window end = that click's time) or leaves it (window end = 10 seconds after that click). Each evaluation covers the 10 seconds before it, excluding the start and including the end. Between those moments, every 10-second span contains the same clicks, so these evaluations cover every possible span. The question is about interest across the whole store, so clicks from different shoppers on different devices count toward the same alert.

**Trailing rows:** without a filter, a burst keeps producing alerts as its clicks leave the window. For example, ten quick clicks give rows counting down 9, 8 … 3 after the burst has ended. Each of those rows is a subset of an alert already sent. It arrives up to 10 seconds late and makes it look as if the spike is still going on. The query therefore keeps only rows where the count rises:

```sql
WHERE eventCount >= 3
  AND eventCount > LAG(eventCount, 1, 0) OVER (LIMIT DURATION(second, 10))
```

`LAG` returns the previous result's count, or 0 if there was none in the last 10 seconds. It doesn't change what is counted: every alert still describes exactly 10 seconds. The first row of a burst shows when it started, and the rows after it show it growing. `LAG` can't be used in the same step as `GROUP BY`, so the counting happens in a `WITH ClickCounts` step first.

Both calculations use `TIMESTAMP BY [timestamp]`, so windows follow the time Flask recorded for each event, not the time it reached Azure.

### 2.3 Route from Stream Analytics to Flask

Both job outputs write **line-separated JSON** to a private Blob container, `clickstreamanalytics`, in separate paths (`traffic/{date}/{time}` and `alerts/{date}/{time}`, date format `yyyy/MM/dd`, time format `HH`).

[`stream_outputs.py`](stream_outputs.py) reads both paths for `GET /api/stream-analytics`:

- **Authentication:** the App Service's system-assigned managed identity has the **Storage Blob Data Reader** role on the storage account. Flask signs in with `DefaultAzureCredential`, so the app has no storage key.
- **Reading:** it reads the 24 newest blobs in each path. A blob is downloaded again only when its ETag changes. Rows the job delivers twice are counted once.
- **Shaping:** traffic is grouped into the latest 30 windows (five minutes) with counts per device. Alerts are listed newest first, up to 20.
- **Caching:** the combined result is cached for 10 seconds, so dashboard viewers don't each trigger storage reads.
- **Errors:** each output reports its own error, so one failing path doesn't hide the other. The Week 10 views keep working.

The dashboard calls the endpoint every 10 seconds and redraws the views without a page reload. **Activity by device** is a stacked column chart of events per window. Hovering over a column shows its UTC window and counts, and **Show as table** lists the rows. **Traffic spikes** lists each alert with its UTC window end and click count.

**Why Blob Storage:** Flask can pull results on its own schedule, the container stays private, and the files remain available for matching a dashboard result to its output row.

**Trade-off:** results take time to appear. A window has to close (up to 10 s) and wait out the job's 5-second late-arrival tolerance, and the output batches writes for up to 1 minute. The server cache and polling can add up to about 20 s more.

## 3. Sample recording results

Tested with the job stopped, using the seven-event recording `shopstream-promotion.json` as sample input for the `clickstream` input and **Test query**.

| Event | Time (UTC) | Type | Device |
| --- | --- | --- | --- |
| e01 | 09:00:02 | page_view | desktop |
| e02 | 09:00:06 | page_view | mobile |
| e03 | 09:00:08 | product_click | mobile |
| e04 | 09:00:09 | product_click | desktop |
| e05 | 09:00:12 | product_click | mobile |
| e06 | 09:00:16 | add_to_cart | desktop |
| e07 | 09:00:24 | product_click | mobile |

**Device traffic**

| windowEnd (UTC) | desktop | mobile |
| --- | ---: | ---: |
| 09:00:10 | 2 | 2 |
| 09:00:20 | 1 | 1 |
| 09:00:30 | 0 | 1 |

The cart action at 09:00:16 (e06) counts toward desktop traffic in the 09:00:20 window. The 09:00:30 window has no desktop row, because a device with no events produces no row.

**Spike alert**

| windowEnd (UTC) | eventCount |
| --- | ---: |
| 09:00:12 | 3 |

### Why e03, e04 and e05 trigger one alert

The three product clicks fall into two different reporting windows:

```
              09:00:00           09:00:10           09:00:20
tumbling      |----- window A ---|----- window B ---|
clicks                 e03 e04     e05
                       :08 :09     :12
sliding                (09:00:02 ──────── 09:00:12]  → 3 clicks
```

In the tumbling view, window A holds e03 and e04, and window B holds e05. Neither reaches three. The sliding window evaluates at each click instead:

| Evaluated when | Window | Clicks | Count | Alert? |
| --- | --- | --- | ---: | --- |
| e03 enters | (08:59:58, 09:00:08] | e03 | 1 | no |
| e04 enters | (08:59:59, 09:00:09] | e03, e04 | 2 | no |
| e05 enters | (09:00:02, 09:00:12] | e03, e04, e05 | 3 | **yes: 09:00:12, count 3** |
| e03 leaves | (09:00:08, 09:00:18] | e04, e05 | 2 | no |
| e04 leaves | (09:00:09, 09:00:19] | e05 | 1 | no |
| e07 enters | (09:00:14, 09:00:24] | e07 | 1 | no: an isolated click |

The span ending at 09:00:12 isn't tied to the 10-second reporting grid, so it contains all three clicks across the 09:00:10 boundary. The clicks come from two shoppers on two devices (mobile, desktop, mobile). The alert is store-wide, so they count together. The isolated click at 09:00:24 never brings the count to three, so it produces no alert.

## 4. Reproduction steps

Replace values in `<angle brackets>` with your own. Never commit connection strings or keys.

### 4.1 Resources

Create these in a dedicated resource group:

1. **Event Hubs namespace** (Standard tier):
   - an event hub named `clickstream` with 2 partitions;
   - under **Consumer groups**, add `streamanalytics` (`$Default` already exists and is used by Flask);
   - under **Shared access policies**, add a policy with **Send** and **Listen** for the Flask app.
2. **Storage account** (StorageV2) with a **private** container named `clickstreamanalytics`.
3. **App Service** on Linux, **Python 3.12**. Under **Identity**, turn on the **system-assigned** managed identity.
4. On the storage account, under **Access control (IAM)**, assign **Storage Blob Data Reader** to the App Service's managed identity.
5. **Stream Analytics job** named `clickstream-analytics`:
   - add the input and outputs in section 4.2;
   - paste [`analytics.sql`](analytics.sql) as the query;
   - keep the default event ordering: late arrival 5 s, out of order 0 s, **Adjust**.

### 4.2 Stream Analytics input and outputs

| Alias | Type | Settings |
| --- | --- | --- |
| `clickstream` | Input | Event Hub `clickstream`, consumer group `streamanalytics`, serialization JSON |
| `clickstreamtraffic` | Output | Blob, container `clickstreamanalytics`, path `traffic/{date}/{time}`, date `yyyy/MM/dd`, time `HH`, JSON, **Line separated** |
| `clickstreamalerts` | Output | Blob, container `clickstreamanalytics`, path `alerts/{date}/{time}`, date `yyyy/MM/dd`, time `HH`, JSON, **Line separated** |

### 4.3 App settings

Set these under App Service **Settings → Environment variables**:

| Name | Value |
| --- | --- |
| `EVENT_HUB_CONNECTION_STR` | `<connection-string>` |
| `EVENT_HUB_NAME` | `clickstream` |
| `SCM_DO_BUILD_DURING_DEPLOYMENT` | `true` |
| `STORAGE_ACCOUNT_URL` | `https://<storage-account>.blob.core.windows.net` |
| `STORAGE_CONTAINER` | `clickstreamanalytics` (optional; this is the default) |
| `TRAFFIC_BLOB_PREFIX` | `traffic/` (optional; this is the default) |
| `ALERTS_BLOB_PREFIX` | `alerts/` (optional; this is the default) |

Storage access uses the managed identity, so no storage secret is needed. Leave the startup command empty. App Service runs `app.py` with Gunicorn's default of one worker, which this app needs, because each process keeps its own event buffer.

### 4.4 Deployment

The app deploys with GitHub Actions ([`.github/workflows`](.github/workflows)): every push to `main` builds the app and deploys it to App Service. To set it up for your own app, open App Service **Deployment Center**, choose **GitHub**, and select this repository and the `main` branch.

To run locally:

```bash
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
export EVENT_HUB_CONNECTION_STR="<connection-string>"
export EVENT_HUB_NAME="clickstream"
export STORAGE_ACCOUNT_URL="https://<storage-account>.blob.core.windows.net"
az login                           # your account also needs Storage Blob Data Reader
flask --app app run
```

### 4.5 Triggering a live spike

1. Start the job with output start time **Now**, and wait for **Running**.
2. Open the deployed store on a desktop browser and open a few products.
3. Open it on a phone, or use browser device emulation (DevTools → toggle device toolbar → choose a phone → reload).
4. Open product details **three or more times within 10 seconds**.
5. Open `/dashboard`. Allow 30–90 seconds for the windows to close and the output to be written. The new windows then appear under **Activity by device**, and the burst appears under **Traffic spikes**.
6. To match an alert to its output row, open the storage container, go to `alerts/<yyyy>/<MM>/<dd>/<HH>/`, and find the row with the same `windowEnd` and `eventCount`.

### 4.6 Clean up

Stop the Stream Analytics job, then delete the assignment resource group, along with any other resource group holding resources for this assignment.

## 5. Use of generative AI

Parts of this assignment were written with the help of an AI assistant (Claude, by Anthropic):
- the event enrichment;
- the Blob Storage reader;
- the dashboard's Stream Analytics views;
- the job query.

Each affected code file says so in a comment at the top, and each AI-assisted section is marked with an `AI-assisted code` comment. I have tested the code and queries and can explain how they work.
