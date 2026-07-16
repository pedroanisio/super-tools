fn main() {
    std::process::exit(repo::run_cli(&std::env::args().collect::<Vec<_>>()));
}
