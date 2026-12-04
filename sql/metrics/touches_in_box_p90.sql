-- Touches in the box per 90: balls the player received inside the opposition box (Ball Receipt events that were not Incomplete, at x >= 102 and 18 <= y <= 62).
SELECT player_id, team_id, count(*) AS total
FROM events
WHERE type = 'Ball Receipt*' AND ball_receipt_outcome IS NULL AND in_box(x, y)
GROUP BY player_id, team_id
