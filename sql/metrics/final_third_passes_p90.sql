-- Passes into the final third per 90: completed passes that start before the final third (x < 80) and end inside it (x >= 80).
SELECT player_id, team_id, count(*) AS total
FROM events
WHERE type = 'Pass' AND pass_outcome IS NULL AND x < 80 AND end_x >= 80
GROUP BY player_id, team_id
