-- Holdings and cost data belong to the user-scoped portfolio tables.

WITH portfolio_fields(keys) AS (
  VALUES (ARRAY[
    'in_portfolio',
    'portfolio_shares',
    'portfolio_avg_cost_per_share',
    'portfolio_acquisition_value',
    'portfolio_dividends_paid',
    'portfolio_purchase_count'
  ]::text[])
)
UPDATE stock_documents
SET document = document - portfolio_fields.keys
FROM portfolio_fields
WHERE document ?| portfolio_fields.keys;

INSERT INTO schema_migrations (version)
VALUES ('013_remove_shared_portfolio_fields')
ON CONFLICT (version) DO NOTHING;
