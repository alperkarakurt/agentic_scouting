-- Pitch geometry shared by the metric files. StatsBomb's pitch is 120 x 80 yards
-- and every team attacks towards x = 120, so the goal being attacked is centred
-- on (120, 40). These are TEMP macros: they exist only while src/metrics.py runs.

-- Straight-line distance in yards from (x, y) to the centre of the goal being attacked.
CREATE OR REPLACE TEMP MACRO goal_distance(x, y) AS
    sqrt(pow(120 - x, 2) + pow(40 - y, 2));

-- Inside the opposition penalty box: 18 yards deep (x 102 to 120), 44 wide (y 18 to 62).
CREATE OR REPLACE TEMP MACRO in_box(x, y) AS
    x >= 102 AND y BETWEEN 18 AND 62;

-- Progressive: ends at least 25% closer to the goal centre than it started
-- (end distance <= 0.75 x start distance), or ends in the box having started outside it.
CREATE OR REPLACE TEMP MACRO is_progressive(x, y, end_x, end_y) AS
    goal_distance(end_x, end_y) <= 0.75 * goal_distance(x, y)
    OR (in_box(end_x, end_y) AND NOT in_box(x, y));
