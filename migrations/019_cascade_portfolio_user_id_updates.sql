-- Carry portfolio data through the existing sign-in flow that updates an account ID.
ALTER TABLE holdings
  DROP CONSTRAINT holdings_user_id_fkey,
  ADD CONSTRAINT holdings_user_id_fkey FOREIGN KEY (user_id) REFERENCES users(id)
    ON UPDATE CASCADE ON DELETE CASCADE;

ALTER TABLE purchase_journal
  DROP CONSTRAINT purchase_journal_user_id_fkey,
  ADD CONSTRAINT purchase_journal_user_id_fkey FOREIGN KEY (user_id) REFERENCES users(id)
    ON UPDATE CASCADE ON DELETE CASCADE;

ALTER TABLE monthly_deposits
  DROP CONSTRAINT monthly_deposits_user_id_fkey,
  ADD CONSTRAINT monthly_deposits_user_id_fkey FOREIGN KEY (user_id) REFERENCES users(id)
    ON UPDATE CASCADE ON DELETE CASCADE;

ALTER TABLE net_dividends
  DROP CONSTRAINT net_dividends_user_id_fkey,
  ADD CONSTRAINT net_dividends_user_id_fkey FOREIGN KEY (user_id) REFERENCES users(id)
    ON UPDATE CASCADE ON DELETE CASCADE;

ALTER TABLE dividend_receipts
  DROP CONSTRAINT dividend_receipts_user_id_fkey,
  ADD CONSTRAINT dividend_receipts_user_id_fkey FOREIGN KEY (user_id) REFERENCES users(id)
    ON UPDATE CASCADE ON DELETE CASCADE;

ALTER TABLE ibkr_dividend_accruals
  DROP CONSTRAINT ibkr_dividend_accruals_user_id_fkey,
  ADD CONSTRAINT ibkr_dividend_accruals_user_id_fkey FOREIGN KEY (user_id) REFERENCES users(id)
    ON UPDATE CASCADE ON DELETE CASCADE;

ALTER TABLE growth_screen_snapshots
  DROP CONSTRAINT growth_screen_snapshots_user_id_fkey,
  ADD CONSTRAINT growth_screen_snapshots_user_id_fkey FOREIGN KEY (user_id) REFERENCES users(id)
    ON UPDATE CASCADE ON DELETE CASCADE;
