-- AI DISCLOSURE: This query was written with the help of an AI assistant
-- (Claude, by Anthropic).
--
-- Stream Analytics job: clickstream-analytics
-- Input alias:   clickstream          (Event Hub "clickstream", JSON)
-- Output aliases: clickstreamtraffic  (Blob: traffic/{date}/{time}, line-separated JSON)
--                 clickstreamalerts   (Blob: alerts/{date}/{time},  line-separated JSON)

-- Step 1: count product_click events in every 10-second span across the store.
-- A sliding window is evaluated each time a click enters or leaves it, so a
-- burst is found even when it crosses a fixed 10-second reporting boundary.
WITH ClickCounts AS (
    SELECT
        COUNT(*) AS eventCount,
        System.Timestamp() AS windowEnd
    FROM
        [clickstream] TIMESTAMP BY [timestamp]
    WHERE event_type = 'product_click'
    GROUP BY
        SlidingWindow(second, 10)
)

-- Device traffic: all store events per device type in fixed, non-overlapping
-- 10-second windows. A device with no events in a window produces no row.
SELECT
    deviceType,
    COUNT(*) AS eventCount,
    System.Timestamp() AS windowEnd
INTO
    [clickstreamtraffic]
FROM
    [clickstream] TIMESTAMP BY [timestamp]
GROUP BY
    deviceType,
    TumblingWindow(second, 10)

-- Spike alerts: at least three product clicks within 10 seconds. Only rows
-- where the count rises are kept. Rows produced when a click leaves the window
-- are subsets of an alert already sent and arrive after the burst has ended.
SELECT
    eventCount,
    windowEnd
INTO
    [clickstreamalerts]
FROM
    ClickCounts
WHERE
    eventCount >= 3
    AND eventCount > LAG(eventCount, 1, 0) OVER (LIMIT DURATION(second, 10))
