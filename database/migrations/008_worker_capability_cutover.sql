-- The effective capability set is computed from grants + reported facts on demand, so no stored copy is kept.
ALTER TABLE hub.workers DROP COLUMN capabilities;
