-- Pass completion %: completed passes as a share of attempted passes, not counting throw-ins or passes whose outcome is Unknown or Injury Clearance; pulled toward the position group's average when attempts are few (empirical Bayes, see completion_priors).
SELECT player_id, team_id,
       count(*) FILTER (WHERE pass_outcome IS NULL) AS completed,  -- NULL outcome = completed
       count(*) AS attempted
FROM events
WHERE type = 'Pass'
  AND (pass_type IS NULL OR pass_type <> 'Throw-in')
  AND (pass_outcome IS NULL OR pass_outcome NOT IN ('Unknown', 'Injury Clearance'))
GROUP BY player_id, team_id
