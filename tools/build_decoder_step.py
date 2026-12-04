"""Makes the edited copy of homr's decoder that omr_service.homr_decoder_fix runs after the first step.

Usage: python build_decoder_step.py <homr's decoder .onnx> <output .onnx>      (needs only the onnx package)

In the copy, each cross-attention node (the MultiHeadAttention nodes whose past key and value are cache_in{4l+2} and
cache_in{4l+3}) takes those cached keys and values as its keys and values, instead of appending new ones made from
`context`; the cross-attention caches are no longer outputs, the nodes that read them (the attention map behind each
symbol's position) read the inputs instead, and what is left unused (the projections of `context`, the input itself)
is dropped. Self-attention and every weight stay as they are. Run when the image is built (Dockerfile), with onnx in
a throwaway environment, so onnx is not in the image.
"""

import sys

import onnx


def build(src, dst):
    model = onnx.load(src)
    graph = model.graph
    cross_outputs = set()
    for node in graph.node:
        if node.op_type != "MultiHeadAttention":
            continue
        past = [name for name in node.input if name.startswith("cache_in")]
        if not past or int(past[0][len("cache_in"):]) % 4 != 2:
            continue  # self-attention
        query, key, value, out = node.input[0], past[0], past[1], node.output[0]
        cross_outputs.update(node.output[1:])
        del node.input[:]
        node.input.extend([query, key, value])
        del node.output[:]
        node.output.extend([out])
    if len(cross_outputs) != 16:
        raise SystemExit(f"expected 8 cross-attention nodes, found {len(cross_outputs) // 2}: not homr 0.7.1's decoder?")
    for node in graph.node:
        for i, name in enumerate(node.input):
            if name in cross_outputs:
                node.input[i] = "cache_in" + name[len("cache_out"):]
    outputs = [o for o in graph.output if o.name not in cross_outputs]
    del graph.output[:]
    graph.output.extend(outputs)
    while True:  # drop nodes whose results nothing reads any more
        used = {name for node in graph.node for name in node.input} | {o.name for o in graph.output}
        dead = [node for node in graph.node if not any(o in used for o in node.output if o)]
        if not dead:
            break
        for node in dead:
            graph.node.remove(node)
    used = {name for node in graph.node for name in node.input}
    for graph_input in list(graph.input):
        if graph_input.name not in used:
            graph.input.remove(graph_input)
    initializers = [t for t in graph.initializer if t.name in used]
    del graph.initializer[:]
    graph.initializer.extend(initializers)
    onnx.checker.check_model(model)
    onnx.save(model, dst)
    print(f"{dst}: {len(graph.node)} nodes, {len(graph.input)} inputs, {len(graph.output)} outputs")


if __name__ == "__main__":
    build(*sys.argv[1:3])
