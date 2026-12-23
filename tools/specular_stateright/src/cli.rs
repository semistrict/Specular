//! Built-in CLI harness (`check`, `simulate`, `trace`, `list-configs`) for
//! Specular Stateright specification crates.

use std::collections::BTreeMap;
use std::fmt::Debug;
use std::hash::Hash;
use std::path::{Path, PathBuf};
use std::process::ExitCode;

use serde::Serialize;
use stateright::{Model, Representative};

use crate::check::{
    check_bfs, check_sym_dfs, check_with_liveness, check_with_liveness_nosym, default_threads,
    print_outcome, simulate, CheckOptions, SimulateOptions, EXIT_ERROR, EXIT_OK, EXIT_VIOLATION,
};
use crate::liveness::{Fairness, LivenessProperty};
use crate::trace::{print_trace_report, validate_trace_file, TraceAdapter, TraceOptions};

type CheckFn = Box<dyn Fn(&CheckOptions) -> i32>;
type SimFn = Box<dyn Fn(&SimulateOptions) -> i32>;
type TraceFn = Box<dyn Fn(&Path, &TraceOptions) -> i32>;

struct RegisteredConfig {
    description: String,
    kind: &'static str,
    check_fn: Option<CheckFn>,
    sim_fn: Option<SimFn>,
    trace_fn: Option<TraceFn>,
}

/// Application builder used by generated `spec/src/main.rs`.
pub struct SpecApp {
    name: String,
    configs: BTreeMap<String, RegisteredConfig>,
    default_trace_config: Option<String>,
}

impl SpecApp {
    pub fn new(name: impl Into<String>) -> Self {
        Self {
            name: name.into(),
            configs: BTreeMap::new(),
            default_trace_config: None,
        }
    }

    /// Register a safety model-checking configuration (BFS, plus simulation support).
    pub fn add_model<M>(
        mut self,
        config_name: impl Into<String>,
        description: impl Into<String>,
        factory: impl Fn() -> M + Send + Sync + 'static,
    ) -> Self
    where
        M: Model + Send + Sync + 'static,
        M::State: Clone + Debug + Eq + Hash + Serialize + Send + Sync + 'static,
        M::Action: Clone + Debug + PartialEq + Send + Sync + 'static,
    {
        let cfg = config_name.into();
        let factory = std::sync::Arc::new(factory);
        let cfg_c = cfg.clone();
        let f_c = std::sync::Arc::clone(&factory);
        let check_fn: CheckFn = Box::new(move |opts| {
            let outcome = check_bfs((f_c)(), opts);
            print_outcome(&cfg_c, "BFS", &outcome);
            outcome.exit_code
        });
        let cfg_s = cfg.clone();
        let f_s = factory;
        let sim_fn: SimFn = Box::new(move |opts| {
            let outcome = simulate((f_s)(), opts);
            print_outcome(&cfg_s, "Simulation", &outcome);
            outcome.exit_code
        });
        self.configs.insert(
            cfg,
            RegisteredConfig {
                description: description.into(),
                kind: "mc",
                check_fn: Some(check_fn),
                sim_fn: Some(sim_fn),
                trace_fn: None,
            },
        );
        self
    }

    /// Register a symmetry-reduced (`Representative`) safety model-checking configuration (DFS + simulation).
    pub fn add_sym_model<M>(
        mut self,
        config_name: impl Into<String>,
        description: impl Into<String>,
        factory: impl Fn() -> M + Send + Sync + 'static,
    ) -> Self
    where
        M: Model + Send + Sync + 'static,
        M::State: Clone + Debug + Eq + Hash + Representative + Serialize + Send + Sync + 'static,
        M::Action: Clone + Debug + PartialEq + Send + Sync + 'static,
    {
        let cfg = config_name.into();
        let factory = std::sync::Arc::new(factory);
        let cfg_c = cfg.clone();
        let f_c = std::sync::Arc::clone(&factory);
        let check_fn: CheckFn = Box::new(move |opts| {
            let outcome = check_sym_dfs((f_c)(), opts);
            print_outcome(&cfg_c, "Sym-DFS", &outcome);
            outcome.exit_code
        });
        let cfg_s = cfg.clone();
        let f_s = factory;
        let sim_fn: SimFn = Box::new(move |opts| {
            let outcome = simulate((f_s)(), opts);
            print_outcome(&cfg_s, "Simulation", &outcome);
            outcome.exit_code
        });
        self.configs.insert(
            cfg,
            RegisteredConfig {
                description: description.into(),
                kind: "mc-sym",
                check_fn: Some(check_fn),
                sim_fn: Some(sim_fn),
                trace_fn: None,
            },
        );
        self
    }

    /// Register a liveness + safety configuration (with `WF`/`SF` fairness and `P ~> Q` properties).
    pub fn add_liveness<M>(
        mut self,
        config_name: impl Into<String>,
        description: impl Into<String>,
        factory: impl Fn() -> (M, Fairness<M::State, M::Action>, Vec<LivenessProperty<M::State>>)
            + Send
            + Sync
            + 'static,
    ) -> Self
    where
        M: Model + Clone + Send + Sync + 'static,
        M::State: Clone + Debug + Eq + Hash + Serialize + Send + Sync + 'static,
        M::Action: Clone + Debug + PartialEq + Send + Sync + 'static,
    {
        let cfg = config_name.into();
        let cfg_c = cfg.clone();
        let check_fn: CheckFn = Box::new(move |opts| {
            let (model, fairness, props) = (factory)();
            let outcome = check_with_liveness_nosym(model, &fairness, &props, opts);
            print_outcome(&cfg_c, "BFS+Liveness", &outcome);
            outcome.exit_code
        });
        self.configs.insert(
            cfg,
            RegisteredConfig {
                description: description.into(),
                kind: "liveness",
                check_fn: Some(check_fn),
                sim_fn: None,
                trace_fn: None,
            },
        );
        self
    }

    /// Register a symmetry-reduced liveness + safety configuration.
    pub fn add_sym_liveness<M>(
        mut self,
        config_name: impl Into<String>,
        description: impl Into<String>,
        factory: impl Fn() -> (M, Fairness<M::State, M::Action>, Vec<LivenessProperty<M::State>>)
            + Send
            + Sync
            + 'static,
    ) -> Self
    where
        M: Model + Clone + Send + Sync + 'static,
        M::State: Clone + Debug + Eq + Hash + Representative + Serialize + Send + Sync + 'static,
        M::Action: Clone + Debug + PartialEq + Send + Sync + 'static,
    {
        let cfg = config_name.into();
        let cfg_c = cfg.clone();
        let check_fn: CheckFn = Box::new(move |opts| {
            let (model, fairness, props) = (factory)();
            let outcome = check_with_liveness(model, &fairness, &props, true, opts);
            print_outcome(&cfg_c, "Sym-DFS+Liveness", &outcome);
            outcome.exit_code
        });
        self.configs.insert(
            cfg,
            RegisteredConfig {
                description: description.into(),
                kind: "liveness-sym",
                check_fn: Some(check_fn),
                sim_fn: None,
                trace_fn: None,
            },
        );
        self
    }

    /// Register an NDJSON trace validation configuration.
    pub fn add_trace<T>(
        mut self,
        config_name: impl Into<String>,
        description: impl Into<String>,
        factory: impl Fn() -> T + Send + Sync + 'static,
    ) -> Self
    where
        T: TraceAdapter + 'static,
    {
        let cfg = config_name.into();
        if self.default_trace_config.is_none() {
            self.default_trace_config = Some(cfg.clone());
        }
        let trace_fn: TraceFn = Box::new(move |path, opts| {
            let adapter = (factory)();
            match validate_trace_file(&adapter, path, opts) {
                Ok(report) => {
                    print_trace_report(&path.display().to_string(), &report);
                    if report.passed {
                        EXIT_OK
                    } else {
                        EXIT_VIOLATION
                    }
                }
                Err(err) => {
                    eprintln!("Error: {err}");
                    EXIT_ERROR
                }
            }
        });
        self.configs.insert(
            cfg,
            RegisteredConfig {
                description: description.into(),
                kind: "trace",
                check_fn: None,
                sim_fn: None,
                trace_fn: Some(trace_fn),
            },
        );
        self
    }

    pub fn run_from_env(self) -> ExitCode {
        let args: Vec<String> = std::env::args().skip(1).collect();
        let code = self.run_args(&args);
        ExitCode::from((code & 0xff) as u8)
    }

    pub fn run_args(&self, args: &[String]) -> i32 {
        let Some(cmd) = args.first().map(String::as_str) else {
            self.print_help();
            return EXIT_ERROR;
        };
        match cmd {
            "-h" | "--help" | "help" => {
                self.print_help();
                EXIT_OK
            }
            "list-configs" => {
                for (name, cfg) in &self.configs {
                    println!("{name}\t{}\t{}", cfg.kind, cfg.description);
                }
                EXIT_OK
            }
            "check" => self.cmd_check(&args[1..]),
            "simulate" => self.cmd_simulate(&args[1..]),
            "trace" => self.cmd_trace(&args[1..]),
            other => {
                eprintln!("Error: unknown subcommand '{other}'.");
                self.print_help();
                EXIT_ERROR
            }
        }
    }

    fn print_help(&self) {
        eprintln!(
            "Specular Stateright runner for {}\n\n\
             Subcommands:\n\
               check        --config NAME [--workers N] [--max-depth D] [--deadlock] [--continue-on-error] [--dump-trace-json FILE]\n\
               simulate     --config NAME [--workers N] [--num-traces N] [--max-depth D] [--deadlock] [--continue-on-error] [--trace-file PREFIX] [--dump-trace-json FILE] [--seed N]\n\
               trace        --trace FILE [--config NAME] [--check-invariants] [--max-silent N] [--progress]\n\
               list-configs\n",
            self.name
        );
    }

    fn cmd_check(&self, args: &[String]) -> i32 {
        let mut config_name = String::from("MC");
        let mut opts = CheckOptions::default();
        let mut i = 0;
        while i < args.len() {
            match args[i].as_str() {
                "-c" | "--config" => {
                    i += 1;
                    let Some(v) = args.get(i) else {
                        eprintln!("Error: --config requires a value");
                        return EXIT_ERROR;
                    };
                    config_name = v.clone();
                }
                "-w" | "--workers" => {
                    i += 1;
                    let Some(v) = args.get(i) else {
                        eprintln!("Error: --workers requires a value");
                        return EXIT_ERROR;
                    };
                    opts.workers = if v == "auto" {
                        default_threads()
                    } else {
                        match v.parse::<usize>() {
                            Ok(n) if n > 0 => n,
                            _ => {
                                eprintln!("Error: invalid --workers '{v}'");
                                return EXIT_ERROR;
                            }
                        }
                    };
                }
                "-d" | "--max-depth" => {
                    i += 1;
                    let Some(v) = args.get(i) else {
                        eprintln!("Error: --max-depth requires a value");
                        return EXIT_ERROR;
                    };
                    match v.parse::<usize>() {
                        Ok(0) => opts.max_depth = None,
                        Ok(d) => opts.max_depth = Some(d),
                        Err(_) => {
                            eprintln!("Error: invalid --max-depth '{v}'");
                            return EXIT_ERROR;
                        }
                    }
                }
                "-D" | "--deadlock" => opts.deadlock_check = true,
                "-C" | "--continue-on-error" => opts.continue_on_error = true,
                "-j" | "--dump-trace-json" => {
                    i += 1;
                    let Some(v) = args.get(i) else {
                        eprintln!("Error: --dump-trace-json requires a value");
                        return EXIT_ERROR;
                    };
                    opts.dump_trace_json = Some(PathBuf::from(v));
                }
                other => {
                    eprintln!("Error: unrecognized check option '{other}'");
                    return EXIT_ERROR;
                }
            }
            i += 1;
        }

        let Some(cfg) = self.configs.get(&config_name) else {
            eprintln!(
                "Error: unknown config '{config_name}'. Available configs: {}",
                self.configs.keys().cloned().collect::<Vec<_>>().join(", ")
            );
            return EXIT_ERROR;
        };
        let Some(run) = &cfg.check_fn else {
            eprintln!("Error: config '{config_name}' does not support `check` (kind: {}).", cfg.kind);
            return EXIT_ERROR;
        };
        run(&opts)
    }

    fn cmd_simulate(&self, args: &[String]) -> i32 {
        let mut config_name = String::from("MC");
        let mut opts = SimulateOptions::default();
        let mut i = 0;
        while i < args.len() {
            match args[i].as_str() {
                "-c" | "--config" => {
                    i += 1;
                    let Some(v) = args.get(i) else {
                        eprintln!("Error: --config requires a value");
                        return EXIT_ERROR;
                    };
                    config_name = v.clone();
                }
                "-w" | "--workers" => {
                    i += 1;
                    let Some(v) = args.get(i) else {
                        eprintln!("Error: --workers requires a value");
                        return EXIT_ERROR;
                    };
                    opts.workers = if v == "auto" {
                        default_threads()
                    } else {
                        match v.parse::<usize>() {
                            Ok(n) if n > 0 => n,
                            _ => {
                                eprintln!("Error: invalid --workers '{v}'");
                                return EXIT_ERROR;
                            }
                        }
                    };
                }
                "-n" | "--num-traces" => {
                    i += 1;
                    let Some(v) = args.get(i) else {
                        eprintln!("Error: --num-traces requires a value");
                        return EXIT_ERROR;
                    };
                    match v.parse::<usize>() {
                        Ok(n) if n > 0 => opts.num_traces = n,
                        _ => {
                            eprintln!("Error: invalid --num-traces '{v}'");
                            return EXIT_ERROR;
                        }
                    }
                }
                "-p" | "-d" | "--max-depth" => {
                    i += 1;
                    let Some(v) = args.get(i) else {
                        eprintln!("Error: --max-depth requires a value");
                        return EXIT_ERROR;
                    };
                    match v.parse::<usize>() {
                        Ok(d) => opts.max_depth = d,
                        Err(_) => {
                            eprintln!("Error: invalid --max-depth '{v}'");
                            return EXIT_ERROR;
                        }
                    }
                }
                "-D" | "--deadlock" => opts.deadlock_check = true,
                "-C" | "--continue-on-error" => opts.continue_on_error = true,
                "-f" | "--trace-file" => {
                    i += 1;
                    let Some(v) = args.get(i) else {
                        eprintln!("Error: --trace-file requires a value");
                        return EXIT_ERROR;
                    };
                    opts.trace_file = Some(PathBuf::from(v));
                }
                "-j" | "--dump-trace-json" => {
                    i += 1;
                    let Some(v) = args.get(i) else {
                        eprintln!("Error: --dump-trace-json requires a value");
                        return EXIT_ERROR;
                    };
                    opts.dump_trace_json = Some(PathBuf::from(v));
                }
                "--seed" => {
                    i += 1;
                    let Some(v) = args.get(i) else {
                        eprintln!("Error: --seed requires a value");
                        return EXIT_ERROR;
                    };
                    match v.parse::<u64>() {
                        Ok(s) => opts.seed = Some(s),
                        Err(_) => {
                            eprintln!("Error: invalid --seed '{v}'");
                            return EXIT_ERROR;
                        }
                    }
                }
                other => {
                    eprintln!("Error: unrecognized simulate option '{other}'");
                    return EXIT_ERROR;
                }
            }
            i += 1;
        }

        let Some(cfg) = self.configs.get(&config_name) else {
            eprintln!(
                "Error: unknown config '{config_name}'. Available configs: {}",
                self.configs.keys().cloned().collect::<Vec<_>>().join(", ")
            );
            return EXIT_ERROR;
        };
        let Some(run) = &cfg.sim_fn else {
            eprintln!("Error: config '{config_name}' does not support `simulate` (kind: {}).", cfg.kind);
            return EXIT_ERROR;
        };
        run(&opts)
    }

    fn cmd_trace(&self, args: &[String]) -> i32 {
        let mut config_name = self
            .default_trace_config
            .clone()
            .unwrap_or_else(|| String::from("Trace"));
        let mut trace_path: Option<PathBuf> = std::env::var_os("JSON").map(PathBuf::from);
        let mut opts = TraceOptions::default();
        let mut i = 0;
        while i < args.len() {
            match args[i].as_str() {
                "-c" | "--config" => {
                    i += 1;
                    let Some(v) = args.get(i) else {
                        eprintln!("Error: --config requires a value");
                        return EXIT_ERROR;
                    };
                    config_name = v.clone();
                }
                "-t" | "--trace" => {
                    i += 1;
                    let Some(v) = args.get(i) else {
                        eprintln!("Error: --trace requires a value");
                        return EXIT_ERROR;
                    };
                    trace_path = Some(PathBuf::from(v));
                }
                "--check-invariants" => opts.check_invariants = true,
                "--progress" => opts.emit_progress = true,
                "--max-silent" => {
                    i += 1;
                    let Some(v) = args.get(i) else {
                        eprintln!("Error: --max-silent requires a value");
                        return EXIT_ERROR;
                    };
                    match v.parse::<usize>() {
                        Ok(n) => opts.max_silent_per_event = n,
                        Err(_) => {
                            eprintln!("Error: invalid --max-silent '{v}'");
                            return EXIT_ERROR;
                        }
                    }
                }
                other => {
                    eprintln!("Error: unrecognized trace option '{other}'");
                    return EXIT_ERROR;
                }
            }
            i += 1;
        }

        let Some(path) = trace_path else {
            eprintln!("Error: --trace FILE (or JSON env var) is required.");
            return EXIT_ERROR;
        };
        let Some(cfg) = self.configs.get(&config_name) else {
            eprintln!(
                "Error: unknown trace config '{config_name}'. Available configs: {}",
                self.configs.keys().cloned().collect::<Vec<_>>().join(", ")
            );
            return EXIT_ERROR;
        };
        let Some(run) = &cfg.trace_fn else {
            eprintln!("Error: config '{config_name}' is not a trace config (kind: {}).", cfg.kind);
            return EXIT_ERROR;
        };
        run(&path, &opts)
    }
}
