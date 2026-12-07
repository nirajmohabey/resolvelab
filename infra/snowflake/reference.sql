SELECT order_ref, order_version, order_status, eligible_for_review,
       TO_CHAR(CONVERT_TIMEZONE('UTC', snapshot_at), 'YYYY-MM-DD"T"HH24:MI:SS"Z"') AS snapshot_at,
       TO_CHAR(CONVERT_TIMEZONE('UTC', cancel_deadline), 'YYYY-MM-DD"T"HH24:MI:SS"Z"') AS cancel_deadline
FROM RESOLVELAB_STAGE.A100.ORDER_FACTS
ORDER BY order_ref, order_version;
