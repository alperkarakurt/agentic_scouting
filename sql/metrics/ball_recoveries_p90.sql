-- Ball recoveries per 90: Ball Recovery events (winning a loose ball), not counting those StatsBomb flags as a failed recovery.
SELECT player_id, team_id, count(*) AS total
FROM events
WHERE type = 'Ball Recovery' AND NOT recovery_failure
GROUP BY player_id, team_id
