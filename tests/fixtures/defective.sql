-- Fixture: the exact defects found during the lab, before they were patched.

-- DEFECT: case-sensitive plan match (was scripts/03_verify_part4_end_to_end.py pattern)
SELECT CASE
         WHEN position('ColumnarScan' IN plan_text) > 0 THEN 'YES'
         ELSE 'NO'
       END AS columnar_enabled
FROM (EXPLAIN (FORMAT TEXT)
      SELECT COUNT(*) FROM ft_vip_fulfillment_risk) AS p(plan_text);

-- DEFECT: FOR SYSTEM_VERSION AS OF is PostgreSQL syntax, rejected by BigQuery
SELECT * FROM `example-project.auraretail_ds.vip_fulfillment_risk`
FOR SYSTEM_VERSION AS OF TIMESTAMP '2026-01-01 00:00:00 UTC';

-- DEFECT: same table with and without time travel in one statement
SELECT a.snapshot_id, b.customer_id
FROM `example-project.auraretail_ds.vip_fulfillment_risk`
       FOR SYSTEM_TIME AS OF TIMESTAMP '2026-01-01 00:00:00 UTC' AS a
JOIN `example-project.auraretail_ds.vip_fulfillment_risk` AS b
  ON a.customer_id = b.customer_id;

-- DEFECT: bare timestamp shifts the snapshot by the UTC offset
SELECT * FROM `example-project.auraretail_ds.vip_fulfillment_risk`
FOR SYSTEM_TIME AS OF 2026-01-01 00:00:00;

-- CORRECT: temp table then join in a second statement
CREATE TEMP TABLE travel AS
SELECT * FROM `example-project.auraretail_ds.vip_fulfillment_risk`
FOR SYSTEM_TIME AS OF TIMESTAMP '2026-01-01 00:00:00 UTC';

SELECT COUNT(*) FROM travel;
