-- Successful dribbles per 90: Dribble events (an attempt to beat an opponent) with outcome Complete.
SELECT player_id, team_id, count(*) AS total
FROM events
WHERE type = 'Dribble' AND dribble_outcome = 'Complete'
GROUP BY player_id, team_id
