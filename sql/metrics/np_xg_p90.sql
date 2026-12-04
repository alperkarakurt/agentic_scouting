-- Non-penalty xG per 90: the sum of StatsBomb's xG over the player's shots, not counting penalties.
SELECT player_id, team_id, sum(shot_xg) AS total
FROM events
WHERE type = 'Shot' AND shot_type <> 'Penalty'
GROUP BY player_id, team_id
