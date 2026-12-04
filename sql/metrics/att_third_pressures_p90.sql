-- Pressures in the attacking third per 90: Pressure events at x >= 80, the third of the pitch nearest the goal the player's team attacks.
SELECT player_id, team_id, count(*) AS total
FROM events
WHERE type = 'Pressure' AND x >= 80
GROUP BY player_id, team_id
