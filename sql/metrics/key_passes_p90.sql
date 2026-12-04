-- Key passes per 90: the player's passes that led straight to a shot (a shot's key_pass_id points to them), set pieces included.
SELECT pass.player_id, pass.team_id, count(DISTINCT pass.event_id) AS total
FROM events shot
JOIN events pass ON pass.match_id = shot.match_id AND pass.event_id = shot.shot_key_pass_id
WHERE shot.type = 'Shot'
GROUP BY pass.player_id, pass.team_id
