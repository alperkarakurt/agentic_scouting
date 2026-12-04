-- Interceptions per 90: Interception events, whatever happened to the ball next.
SELECT player_id, team_id, count(*) AS total
FROM events
WHERE type = 'Interception'
GROUP BY player_id, team_id
