SELECT anon_1.neighbor_id, anon_1.neighbor_type, anon_1.edge_relation, anon_1.edge_weight, anon_1.extraction_method 
FROM (SELECT anon_2.neighbor_id AS neighbor_id, anon_2.neighbor_type AS neighbor_type, anon_2.edge_relation AS edge_relation, anon_2.edge_weight AS edge_weight, anon_2.extraction_method AS extraction_method, row_number() OVER (PARTITION BY anon_2.neighbor_id ORDER BY coalesce(anon_2.edge_weight, %(coalesce_1)s) DESC, CASE WHEN (anon_2.extraction_method = %(extraction_method_1)s) THEN %(param_1)s ELSE %(param_2)s END ASC, anon_2.edge_id) AS rn 
FROM (SELECT brain.graph_edges.target_id AS neighbor_id, brain.graph_edges.target_type AS neighbor_type, brain.graph_edges.relation AS edge_relation, brain.graph_edges.weight AS edge_weight, brain.graph_edges.extraction_method AS extraction_method, brain.graph_edges.id AS edge_id 
FROM brain.graph_edges 
WHERE brain.graph_edges.source_id = %(source_id_1)s AND brain.graph_edges.source_type = %(source_type_1)s AND brain.graph_edges.agent_id = %(agent_id_1)s AND (brain.graph_edges.relation NOT IN (__[POSTCOMPILE_relation_1])) AND (brain.graph_edges.target_type != %(target_type_1)s OR (brain.graph_edges.target_id NOT IN (SELECT heart.procedures.id 
FROM heart.procedures 
WHERE heart.procedures.kind = %(kind_1)s)) AND (brain.graph_edges.target_id NOT IN (SELECT heart.procedures.id 
FROM heart.procedures 
WHERE heart.procedures.kind = %(kind_2)s))) AND (brain.graph_edges.target_type != %(target_type_2)s OR brain.graph_edges.target_id IN (SELECT brain.decisions.id 
FROM brain.decisions 
WHERE (coalesce(brain.decisions.outcome, %(coalesce_2)s) NOT IN (__[POSTCOMPILE_coalesce_3])))) UNION ALL SELECT brain.graph_edges.source_id AS neighbor_id, brain.graph_edges.source_type AS neighbor_type, brain.graph_edges.relation AS edge_relation, brain.graph_edges.weight AS edge_weight, brain.graph_edges.extraction_method AS extraction_method, brain.graph_edges.id AS edge_id 
FROM brain.graph_edges 
WHERE brain.graph_edges.target_id = %(target_id_1)s AND brain.graph_edges.target_type = %(target_type_3)s AND brain.graph_edges.agent_id = %(agent_id_2)s AND (brain.graph_edges.relation NOT IN (__[POSTCOMPILE_relation_2])) AND (brain.graph_edges.source_type != %(source_type_2)s OR (brain.graph_edges.source_id NOT IN (SELECT heart.procedures.id 
FROM heart.procedures 
WHERE heart.procedures.kind = %(kind_1)s)) AND (brain.graph_edges.source_id NOT IN (SELECT heart.procedures.id 
FROM heart.procedures 
WHERE heart.procedures.kind = %(kind_2)s))) AND (brain.graph_edges.source_type != %(source_type_3)s OR brain.graph_edges.source_id IN (SELECT brain.decisions.id 
FROM brain.decisions 
WHERE (coalesce(brain.decisions.outcome, %(coalesce_2)s) NOT IN (__[POSTCOMPILE_coalesce_3]))))) AS anon_2) AS anon_1 
WHERE anon_1.rn = %(rn_1)s ORDER BY coalesce(anon_1.edge_weight, %(coalesce_4)s) DESC, anon_1.neighbor_id 
 LIMIT %(param_3)s