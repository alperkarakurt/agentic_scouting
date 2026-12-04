-- xA per 90: the StatsBomb xG of the shots that came straight from the player's passes (each shot's key_pass_id points to the pass before it).
SELECT pass.player_id, pass.team_id, sum(shot.shot_xg) AS total
FROM events shot
JOIN events pass ON pass.match_id = shot.match_id AND pass.event_id = shot.shot_key_pass_id
WHERE shot.type = 'Shot'
GROUP BY pass.player_id, pass.team_id
