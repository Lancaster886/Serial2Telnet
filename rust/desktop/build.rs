fn main() {
    if std::env::var("CARGO_CFG_TARGET_OS").as_deref() == Ok("windows") {
        println!("cargo:rerun-if-changed=app.rc");
        println!("cargo:rerun-if-changed=../../assets/app.ico");
        embed_resource::compile_for("app.rc", ["serial-telnet-desktop"], embed_resource::NONE)
            .manifest_required()
            .expect("compile the Windows application icon");
    }
}
