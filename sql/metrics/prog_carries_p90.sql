-- Progressive carries per 90: carries that end at least 25% closer to the goal centre (120, 40) than they started, or end in the opposition box having started outside it.
SELECT player_id, team_id, count(*) AS total
FROM events
WHERE type = 'Carry' AND is_progressive(x, y, end_x, end_y)
GROUP BY player_id, team_id
