-- Tackles won per 90: Duel events of type Tackle with outcome Won, Success In Play or Success Out (the data's other tackle outcomes are Lost In Play and Lost Out).
SELECT player_id, team_id, count(*) AS total
FROM events
WHERE type = 'Duel' AND duel_type = 'Tackle'
  AND duel_outcome IN ('Won', 'Success In Play', 'Success Out')
GROUP BY player_id, team_id
