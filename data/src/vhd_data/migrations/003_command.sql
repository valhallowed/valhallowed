-- The broker's table (B3, B4): each command's place in its world's queue and its audit, in one row,
-- and each request refused at issue, which has no key. Only the broker writes it.
--
-- state: created (waiting for its world's poll), handed (given to its world, with no outcome yet),
-- ran or refused (its world's outcome, or a refusal at issue), expired (never handed before
-- expires_at). A refusal at issue names its issuer, verb and player as far as the request could be
-- read: a body that could not be parsed has neither issuer nor verb.
CREATE TABLE command (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    world text NOT NULL,
    issuer jsonb,
    issuer_player text,
    verb text,
    player text,
    args jsonb,
    key text UNIQUE CHECK (key ~ '^[0-9a-f]{32}$'),
    reply jsonb,
    state text NOT NULL CHECK (state IN ('created', 'handed', 'ran', 'refused', 'expired')),
    reason text,
    detail text,
    issued_at timestamptz NOT NULL,
    expires_at timestamptz,
    handed_at timestamptz,
    finished_at timestamptz,
    CHECK ((key IS NULL) = (expires_at IS NULL)),
    CHECK (key IS NOT NULL OR state = 'refused'),
    CHECK (expires_at IS NULL OR expires_at > issued_at)
);
-- A world's due commands, oldest first.
CREATE INDEX command_due ON command (world, id) WHERE state IN ('created', 'handed');
-- An issuer's requests and a world's commands in the trailing minute.
CREATE INDEX command_issuer ON command (issuer_player, issued_at);
CREATE INDEX command_world ON command (world, issued_at);

-- Who is in each world, by platform id, for the broker's player-absent: the live_player rule (its
-- world's newest session, not left), seen within three of the plugin's 30 s position intervals by
-- the database's clock, as the web map reads it. Not the web map's: it carries the ids the web map
-- never sees.
CREATE VIEW present_player WITH (security_barrier) AS
SELECT w.name AS world, p.id AS player
FROM world w
CROSS JOIN LATERAL (
    SELECT s.id FROM session s WHERE s.world_id = w.id ORDER BY s.received_at DESC LIMIT 1
) newest
CROSS JOIN player p
CROSS JOIN LATERAL (
    SELECT at, received_at FROM position
    WHERE session_id = newest.id AND player_id = p.id
    ORDER BY at DESC LIMIT 1
) pos
LEFT JOIN LATERAL (
    SELECT joined, at FROM presence
    WHERE session_id = newest.id AND player_id = p.id
    ORDER BY at DESC LIMIT 1
) pres ON true
WHERE (coalesce(pres.joined, true) OR pres.at < pos.at)
  AND pos.received_at > now() - interval '90 seconds';
