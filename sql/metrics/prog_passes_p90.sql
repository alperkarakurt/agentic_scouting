-- Progressive passes per 90: completed open-play passes (not corners, free kicks, throw-ins, goal kicks or kick-offs) that end at least 25% closer to the goal centre (120, 40) than they started, or end in the opposition box having started outside it.
SELECT player_id, team_id, count(*) AS total
FROM events
WHERE type = 'Pass'
  AND pass_outcome IS NULL  -- completed
  AND (pass_type IS NULL OR pass_type NOT IN ('Corner', 'Free Kick', 'Throw-in', 'Goal Kick', 'Kick Off'))
  AND is_progressive(x, y, end_x, end_y)
GROUP BY player_id, team_id
