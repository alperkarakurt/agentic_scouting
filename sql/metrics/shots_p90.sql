-- Shots per 90: the player's shots, not counting penalties.
SELECT player_id, team_id, count(*) AS total
FROM events
WHERE type = 'Shot' AND shot_type <> 'Penalty'
GROUP BY player_id, team_id
