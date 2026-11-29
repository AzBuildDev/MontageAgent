"""Fixed read-only SDK grade metadata; public API parameters remain partial."""

NATIVE_GRADE_HELPERS = '''
def grade_json(value, depth=0):
    if depth > 8:
        raise ValueError("grade metadata nesting exceeds bound")
    if value is None or type(value) is bool:
        return value
    if type(value) in (int, float):
        if value != value or abs(value) > 10**12:
            raise ValueError("grade metadata number is not bounded")
        return value
    if type(value) is str and len(value) <= 4096:
        return value
    if type(value) in (list, tuple) and len(value) <= 256:
        return [grade_json(v, depth+1) for v in value]
    if type(value) is dict and len(value) <= 256:
        result = {}
        for key, val in value.items():
            if type(key) not in (str, int) or len(str(key)) > 4096 or str(key) in result:
                raise ValueError("grade metadata key is invalid")
            result[str(key)] = grade_json(val, depth+1)
        return result
    raise ValueError("grade metadata is not a bounded native JSON value")

def grade_graph(graph):
    if graph is None:
        return {"available": False}
    count = integer(graph.GetNumNodes())
    if not 0 <= count <= 64:
        raise ValueError("grade graph exceeds the complete node bound")
    nodes = []
    for index in range(1, count+1):
        nodes.append({"node_index": index, "lut": grade_json(graph.GetLUT(index)),
            "cache_mode": grade_json(graph.GetNodeCacheMode(index)),
            "label": grade_json(graph.GetNodeLabel(index)), "tools": grade_json(graph.GetToolsInNode(index))})
    return {"available": True, "num_nodes": count, "nodes": nodes,
        "grade_parameters_complete": False}

def grade_boundary(item):
    groups = p.GetColorGroupsList()
    if groups is not None and (not isinstance(groups, (list, tuple)) or len(groups) > 64):
        raise ValueError("grade color-group inventory exceeds bound")
    group_rows = [{"name": grade_json(group.GetName()), "pre_clip_graph": grade_graph(group.GetPreClipNodeGraph()),
        "post_clip_graph": grade_graph(group.GetPostClipNodeGraph())} for group in groups] if groups is not None else None
    group = item.GetColorGroup()
    versions = {"current": grade_json(item.GetCurrentVersion()),
        "local": grade_json(item.GetVersionNameList(0)), "remote": grade_json(item.GetVersionNameList(1))}
    for name in ("local", "remote"):
        if versions[name] is not None and (not isinstance(versions[name], list) or len(versions[name]) > 64
                or any(not isinstance(v,str) for v in versions[name])):
            raise ValueError("grade version inventory is invalid")
    return {"capabilities": {"snapshot_only": True, "grade_parameters_complete": False,
            "mutation_capabilities": []},
        "item": {"id": item.GetUniqueId(), "name": item.GetName(), "versions": versions,
            "node_graph": grade_graph(item.GetNodeGraph()), "color_group": grade_json(group.GetName()) if group else None,
            "cache": {"color_output": grade_json(item.GetIsColorOutputCacheEnabled()),
                "fusion_output": grade_json(item.GetIsFusionOutputCacheEnabled())}},
        "timeline_graph": grade_graph(t.GetNodeGraph()),
        "color_groups": {"count": len(groups) if groups is not None else None, "groups": group_rows},
        "gallery": {"available": p.GetGallery() is not None}}
'''
