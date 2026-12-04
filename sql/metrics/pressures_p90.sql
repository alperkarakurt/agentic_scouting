-- Pressures per 90: Pressure events, where the player closes down an opponent who is receiving, carrying or releasing the ball.
SELECT player_id, team_id, count(*) AS total
FROM events
WHERE type = 'Pressure'
GROUP BY player_id, team_id
