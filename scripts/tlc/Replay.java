import java.nio.file.Files;
import java.nio.file.Path;
import java.util.Arrays;
import java.util.List;

import tlc2.module.Json;
import tlc2.tool.TLCState;
import tlc2.tool.impl.FastTool;
import tlc2.util.FP64;
import tlc2.value.impl.RecordValue;
import tlc2.value.impl.TupleValue;
import util.SimpleFilenameToStream;
import util.ToolIO;

/** Check the supplied states directly. A search may find a different violation first. */
public class Replay {
    public static void main(String[] args) throws Exception {
        FP64.Init(0);
        Path source = Path.of(args[1]).toAbsolutePath().getParent();
        Path directory = Path.of(args[2]).toAbsolutePath().getParent();
        ToolIO.setUserDir(directory.toString());
        var tool = new FastTool("SpecularReplay", "SpecularReplay", new SimpleFilenameToStream(source.toString()));
        String result = check(tool, args[0], directory);
        Files.writeString(directory.resolve("outcome"), result);
    }

    private static String check(FastTool tool, String name, Path directory) throws Exception {
        if (tool.hasAlias()) return "ALIAS may hide the original state values";
        if (tool.checkAssumptions() != 0) return "model assumptions failed";
        int index = Arrays.asList(tool.getInvNames()).indexOf(name);
        if (index < 0) return "invariant " + name + " is not configured";
        var invariant = tool.getInvariants()[index];
        var root = tool.getSpecProcessor().getRootModule();
        var trace = (TupleValue) tool.eval(root.getOpDef("SpecularReplayStates").getBody());
        TLCState previous = null;
        for (int i = 0; i < trace.elems.length; i++) {
            int step = i + 1;
            boolean last = step == trace.elems.length;
            var row = (RecordValue) trace.elems[i];
            var state = TLCState.Empty.createEmpty();
            var vars = List.of(state.getVarsAsStrings());
            if (row.names.length != vars.size()) return "incomplete state " + step;
            for (int j = 0; j < row.names.length; j++) {
                if (!vars.contains(row.names[j].toString())) return "unknown variable in state " + step;
                state.bind(row.names[j], row.values[j]);
            }
            if (!tool.isGoodState(state)) return "incomplete state " + step;
            if (previous == null) {
                var init = tool.getInitStateSpec();
                for (int j = 0; j < init.size(); j++) {
                    if (!tool.isValid(init.elementAt(j), state)) return "state 1 does not satisfy Init";
                }
            } else {
                state.setPredecessor(previous);
                if (!tool.isValid(tool.getNextStateSpec(), previous, state))
                    return "step " + i + " -> " + step + " does not satisfy Next";
            }
            // TLC evaluates constraints before invariants, even on the last state.
            // A false state constraint also short-circuits the action constraint.
            String constraint = "state constraint";
            try {
                if (!tool.isInModel(state)) {
                    if (!last) return "state constraint excludes state " + step;
                } else if (previous != null) {
                    constraint = "action constraint";
                    if (!tool.isInActions(previous, state) && !last)
                        return "action constraint excludes step " + i + " -> " + step;
                }
            } catch (RuntimeException e) {
                return constraint + " failed to evaluate at state " + step;
            }
            boolean holds = tool.isValid(invariant, state);
            if (last && holds) return "state " + step + " satisfies " + name;
            if (!last && !holds) return name + " already fails at state " + step;
            previous = state;
        }
        if (Files.exists(directory.resolve("compare-json"))) {
            Files.writeString(directory.resolve("states.json"), Json.toJson(trace).val.toString());
        }
        return "confirmed";
    }
}
