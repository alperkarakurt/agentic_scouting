-- Non-penalty goals per 90: the player's shots that were goals, not counting penalties (own goals are separate events and never count).
SELECT player_id, team_id, count(*) AS total
FROM events
WHERE type = 'Shot' AND shot_outcome = 'Goal' AND shot_type <> 'Penalty'
GROUP BY player_id, team_id
