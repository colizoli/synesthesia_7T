#!/usr/bin/env python3
"""
Laminar 7T pipeline (after Sharoh et al., PNAS 2019), steps 0-4 for one subject/run.

Every series stores each image twice in consecutive volumes (0,1), (2,3), ...: one prescan-
normalized copy and one non-normalized copy, but NOT always in the same order. Within each pair
the same copy type always has the higher mean intensity (the normalization field is fixed), so
volumes are selected per pair by "higher" or "lower" mean, not by even/odd index.

The inverted IR-EPI (series 7, VASO sequence) holds two contrasts: dark images read shortly after
the inversion (T1-weighted) and bright, recovered images. Series 9 holds only bright images.

  Step 0  check_split : per-volume means, pair layout, and mean images of the "high" and "low"
                        copies per series, to decide which copy is the normalized one
          split       : keep one copy per pair (KEEP below); split series 7 into dark and bright
                        images; set the volume TR in the functional header
  Step 1  mc       : motion correction + mean images (mcflirt replaces spm_realign)
  Step 2  strip    : skull removal of the mean images -> masks for manual editing
          apply    : apply the (manually edited) masks -> *_brain images
  Step 3  t1w      : T1-weighted EPI = series 7 dark / denominator (T1W_DENOMINATOR: series 7
                     bright images, same scan, or series 9). The ratio cancels receive bias,
                     prescan normalization and proton density (replaces the paper's
                     divide-by-smoothed-mean-functional B1 correction).
  Step 4  coreg    : candidate rigid transforms IR-EPI -> mean functional (header/identity,
                     mri_robust_register, FLIRT NMI, AFNI 3dAllineate NMI), each resampled onto
                     the functional grid with QC images. The functional data are never resampled.
          finalize : copy the candidate you chose by eye (or your own manual matrix) to
                     t1w_in_func.nii.gz

Requires FSL, FreeSurfer (mri_synthstrip, mri_robust_register, lta_convert) and AFNI on your PATH.

Usage:
  python laminar_preproc_steps0to4.py --steps check_split
  # ...compare the *_pairhigh_mean / *_pairlow_mean images, set KEEP in the configuration...
  python laminar_preproc_steps0to4.py                                  # split, mc, strip
  # ...edit the masks in fsleyes/freeview (the script lists them)...
  python laminar_preproc_steps0to4.py --steps apply,t1w,coreg
  # ...inspect coreg/*_qc.png and the fsleyes overlays, pick the best candidate...
  python laminar_preproc_steps0to4.py --steps finalize --choose robust_epi
  python laminar_preproc_steps0to4.py --steps finalize --choose manual --manual-mat my_nudge.mat

"""

import argparse
import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

# --------------------------------------------------------------------------------------
# Configuration: edit these for your data
# --------------------------------------------------------------------------------------
SUBJECT = "sub-XXXX"                                            # second pilot subject
NIFTI_DIR = Path("/project/2426178.01/7T_fMRI/pilot_7T/sub-8324//nifti").expanduser()            # dcm2niix output
OUT_DIR = Path("/project/2426178.01/7T_fMRI/pilot_7T/derivatives/sub-8324/preproc").expanduser() # all results go here

RAW = {
    "func_AP": NIFTI_DIR / "3depi_fmri_VPF_AP_p9mm_198mmFOVy_3p762sTRvol_13.nii.gz",
    "ir7": NIFTI_DIR / "VPF_3depi_IR_T1w_p9mm_7.nii.gz",   # inverted (TI 850 ms)
    "ir9": NIFTI_DIR / "VPF_3depi_IR_T1w_p9mm_9.nii.gz",   # no inversion, same geometry
}
# Volume TR of the functional run. The files hold two volumes per time point (normalized and
# non-normalized, interleaved), so e.g. 240 volumes in the file = 120 real volumes x 3.762 s.
VOLUME_TR = 3.762

# Which copy to keep in each pair of volumes, per series:
#   "pair_high" : the copy with the higher mean intensity in each consecutive pair (0,1), (2,3), ...
#   "pair_low"  : the copy with the lower mean intensity
#   "none"      : keep all volumes (series not doubled)
#   [0, 4, ...] : explicit 0-based volume indices (fsleyes numbering)
# The normalized copy should be the same type ("high" or "low") in every series, since the
# normalization field is the same. Run --steps check_split, look at the images, then fill in.
#
# pair_low is the normalized copy.
# The non-normalized image is bright near the coil elements at the edge of the head and darker in the center.
# pairhigh has the higher mean intensity overall, yet a darker center than pairlow, so its extra signal must sit at the edges:
# that's the coil profile. pairlow is flatter, which is what prescan normalization produces.
# The normalization also explains why the normalized copy has the lower mean: it mainly scales down the bright edges.
KEEP = {
    "func_AP": "pair_low",
    "ir7": "pair_low",
    "ir9": "pair_low",
}

# Denominator for the T1w ratio: "ir7_bright" (recovered images from the same IR scan: no time
# gap, no motion between numerator and denominator) or "ir9" (separate no-inversion scan).
T1W_DENOMINATOR = "ir7_bright"
DARK_BRIGHT_MIN_RATIO = 1.5  # series 7 counts as two contrasts if bright/dark means exceed this

IR_MOTION_THRESH_MM = 0.2   # realign numerator to denominator only if they moved more than this
CANDIDATES_FSLMAT = ["header", "robust_epi", "robust_nmi_t1w", "flirt_nmi_t1w"]
CANDIDATES_AFNI = ["afni_nmi_t1w"]

# --------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------
LOG_FILE = OUT_DIR / f"{SUBJECT}_preproc_log.txt"
COREG_DIR = OUT_DIR / "coreg"


def log(msg):
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{stamp}] {msg}"
    print(line)
    with open(LOG_FILE, "a") as f:
        f.write(line + "\n")


def run(cmd, fatal=True):
    """Run a command (list of strings), log it. Stop on failure unless fatal=False."""
    cmd = [str(c) for c in cmd]
    log("RUN  " + " ".join(cmd))
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.stdout.strip():
        log(result.stdout.strip()[-2000:])
    if result.returncode != 0:
        log("ERROR " + result.stderr.strip()[-2000:])
        if fatal:
            sys.exit(f"Command failed: {cmd[0]} (see {LOG_FILE})")
        return None
    return result


def nii(name, folder=None):
    return (folder or OUT_DIR) / f"{name}.nii.gz"


def done(*paths, overwrite=False):
    if overwrite:
        return False
    if all(Path(p).exists() for p in paths):
        log("SKIP outputs exist: " + ", ".join(Path(p).name for p in paths))
        return True
    return False


def require(*paths):
    missing = [Path(p).name for p in paths if not Path(p).exists()]
    if missing:
        sys.exit("Missing input(s): " + ", ".join(missing) + " (run the earlier steps first)")


def check_tools(tools):
    missing = [t for t in tools if shutil.which(t) is None]
    if missing:
        sys.exit("Not found on PATH: " + ", ".join(missing) +
                 "\nLoad FSL / FreeSurfer / AFNI in this shell first.")


def identity_mat():
    path = OUT_DIR / "identity.mat"
    if not path.exists():
        path.write_text("1 0 0 0\n0 1 0 0\n0 0 1 0\n0 0 0 1\n")
    return path


def rms_mm(mat, ref):
    """RMS displacement (mm) of an FSL matrix relative to identity, over the ref volume."""
    res = run(["rmsdiff", mat, identity_mat(), ref], fatal=False)
    try:
        return float(res.stdout.split()[0])
    except (AttributeError, IndexError, ValueError):
        return float("nan")


# --------------------------------------------------------------------------------------
# Step 0: one copy per pair of volumes; split series 7 into dark and bright images
# --------------------------------------------------------------------------------------
def vol_means(src):
    return [float(v) for v in run(["fslstats", "-t", src, "-M"]).stdout.split()]


def select_indices(means, mode):
    n = len(means)
    if mode == "none":
        return list(range(n))
    if isinstance(mode, (list, tuple)):
        bad = [i for i in mode if not (0 <= int(i) < n)]
        if bad:
            sys.exit(f"Volume indices out of range 0-{n - 1}: {bad}")
        return [int(i) for i in mode]
    if mode in ("pair_high", "pair_low"):
        if n % 2:
            sys.exit(f"{n} volumes is odd: cannot form pairs. Use an explicit index list.")
        keep = []
        for k in range(0, n, 2):
            first_higher = means[k] >= means[k + 1]
            keep.append(k if first_higher == (mode == "pair_high") else k + 1)
        return keep
    sys.exit(f"Unknown KEEP mode: {mode!r}")


def dark_bright(means, idx):
    """Split selected volumes into dark and bright groups (two contrasts in series 7)."""
    vals = [means[i] for i in idx]
    lo, hi = min(vals), max(vals)
    if lo <= 0 or hi / lo < DARK_BRIGHT_MIN_RATIO:
        return idx, []
    thr = (lo + hi) / 2
    return [i for i in idx if means[i] < thr], [i for i in idx if means[i] >= thr]


def fmt_idx(idx):
    return ",".join(str(i) for i in idx)


def step_check_split(args):
    check_dir = OUT_DIR / "split_check"
    check_dir.mkdir(exist_ok=True)
    for name, src in RAW.items():
        means = vol_means(src)
        n = len(means)
        (check_dir / f"{name}_vol_means.txt").write_text("\n".join(map(str, means)) + "\n")
        log(f"{name}: {n} volumes")
        if n < 2 or n % 2:
            log(f"  {name}: odd number of volumes, not a doubled series -> use 'none' or a list")
            continue
        diffs, first_high = [], 0
        for k in range(0, n, 2):
            a, b = means[k], means[k + 1]
            diffs.append(abs(a - b) / ((a + b) / 2))
            first_high += a >= b
        log(f"  pairs: within-pair difference median {100 * sorted(diffs)[len(diffs) // 2]:.1f}% "
            f"(range {100 * min(diffs):.1f}-{100 * max(diffs):.1f}%); first copy is the higher "
            f"one in {first_high}/{n // 2} pairs"
            + ("  -> order varies, use pair_high/pair_low" if 0 < first_high < n // 2 else ""))
        if n <= 16:
            log("  means: " + ", ".join(f"[{i}] {m:.0f}" for i, m in enumerate(means)))
        for mode in ["pair_high", "pair_low"]:
            idx = select_indices(means, mode)
            dark, bright = dark_bright(means, idx)
            tag = mode.replace("_", "")
            if bright:
                log(f"  {mode}: dark volumes {fmt_idx(dark)}, bright volumes {fmt_idx(bright)}")
                for label, sub in [("dark", dark), ("bright", bright)]:
                    run(["fslselectvols", "-i", src, "-o",
                         nii(f"{name}_{tag}_{label}_mean", check_dir), f"--vols={fmt_idx(sub)}", "-m"])
            else:
                run(["fslselectvols", "-i", src, "-o", nii(f"{name}_{tag}_mean", check_dir),
                     f"--vols={fmt_idx(idx)}", "-m"])
    log("Decide which copy is prescan-normalized: the NON-normalized mean image is bright at the "
        "periphery near the coil elements and dark in the center; the normalized one is flatter. "
        "Compare, e.g.:\n  fsleyes " + " ".join(
            str(nii(f"ir9_{t}_mean", check_dir)) for t in ["pairhigh", "pairlow"]) + " &\n"
        "Then set KEEP at the top of this script and run:  --steps split,mc,strip")


def step_split(args):
    unset = [k for k, v in KEEP.items()
             if not (v in ("pair_high", "pair_low", "none") or (isinstance(v, (list, tuple)) and v))]
    if unset:
        sys.exit("Set KEEP ('pair_high', 'pair_low', 'none' or a list of indices) for: "
                 + ", ".join(unset) + " (run --steps check_split first)")
    for name, src in RAW.items():
        out = nii(name)
        if done(out, overwrite=args.overwrite):
            continue
        means = vol_means(src)
        idx = select_indices(means, KEEP[name])
        if name == "ir7":
            dark, bright = dark_bright(means, idx)
            if not bright:
                log("WARNING ir7: no separate dark/bright contrasts found; keeping all selected "
                    "volumes as ir7. Set T1W_DENOMINATOR = 'ir9'.")
            run(["fslselectvols", "-i", src, "-o", out, f"--vols={fmt_idx(dark)}"])
            log(f"ir7: dark (T1-weighted) volumes {fmt_idx(dark)} -> {out.name}")
            if bright:
                run(["fslselectvols", "-i", src, "-o", nii("ir7_bright"), f"--vols={fmt_idx(bright)}"])
                log(f"ir7: bright (recovered) volumes {fmt_idx(bright)} -> ir7_bright.nii.gz")
            continue
        tmp = nii(f"{name}_tmp")
        run(["fslselectvols", "-i", src, "-o", tmp, f"--vols={fmt_idx(idx)}"])
        if name == "func_AP":
            run(["fslmerge", "-tr", out, tmp, VOLUME_TR])   # also fixes pixdim4
            run(["imrm", tmp])
        else:
            run(["immv", tmp, out])
        log(f"{name}: kept volumes {fmt_idx(idx) if len(idx) <= 16 else str(len(idx)) + ' volumes'} "
            f"-> {out.name} ({run(['fslval', out, 'dim4']).stdout.strip()} volumes)")


# --------------------------------------------------------------------------------------
# Step 1: motion correction + mean image
# --------------------------------------------------------------------------------------
def realign_and_mean(src, name, overwrite):
    mc, mean = nii(f"{name}_mc"), nii(f"{name}_mean")
    if done(mc, mean, overwrite=overwrite):
        return
    n = int(run(["fslval", src, "dim4"]).stdout.strip())
    if n < 2:   # a single volume needs no realignment
        run(["imcp", src, mc])
        run(["imcp", src, mean])
        return
    run(["mcflirt", "-in", src, "-out", OUT_DIR / f"{name}_mc",
         "-meanvol", "-stages", "4", "-sinc_final",
         "-mats", "-plots", "-rmsrel", "-rmsabs"])
    run(["fslmaths", mc, "-Tmean", mean])


def ir_series():
    names = ["ir9", "ir7"]
    if nii("ir7_bright").exists():
        names.append("ir7_bright")
    return names


def step_mc(args):
    require(nii("func_AP"), nii("ir9"), nii("ir7"))
    realign_and_mean(nii("func_AP"), "func_AP", args.overwrite)
    for name in ir_series():
        realign_and_mean(nii(name), name, args.overwrite)
    par = OUT_DIR / "func_AP_mc.par"
    run(["fsl_tsplot", "-i", par, "-t", "Rotations (rad)", "--start=1", "--finish=3",
         "-a", "x,y,z", "-o", OUT_DIR / "func_AP_mc_rot.png"])
    run(["fsl_tsplot", "-i", par, "-t", "Translations (mm)", "--start=4", "--finish=6",
         "-a", "x,y,z", "-o", OUT_DIR / "func_AP_mc_trans.png"])


# --------------------------------------------------------------------------------------
# Step 2: skull removal
# --------------------------------------------------------------------------------------
def synthstrip(name, overwrite):
    mask = nii(f"{name}_mean_mask")
    if done(mask, overwrite=overwrite):
        return
    run(["mri_synthstrip", "-i", nii(f"{name}_mean"),
         "-o", nii(f"{name}_mean_brain"), "-m", mask])


def automask(name, clfrac, overwrite):
    mask = nii(f"{name}_mean_mask")
    if done(mask, overwrite=overwrite):
        return
    run(["3dAutomask", "-overwrite", "-prefix", mask,
         "-clfrac", clfrac, "-dilate", "1", nii(f"{name}_mean")])


def masked_series():
    """Series whose mean image gets a brain mask: functional, ir9, and the T1w denominator."""
    names = ["func_AP", "ir9"]
    if T1W_DENOMINATOR not in names:
        names.append(T1W_DENOMINATOR)
    return names


def step_strip(args):
    require(*[nii(f"{n}_mean") for n in masked_series()])
    if args.func_strip == "automask":
        automask("func_AP", args.clfrac, args.overwrite)
    else:
        synthstrip("func_AP", args.overwrite)
    for name in masked_series()[1:]:
        synthstrip(name, args.overwrite)
    log("Masks written. Edit these by hand (inferior occipital / cerebellar boundary near the "
        "ROI): " + ", ".join(f"{n}_mean_mask" for n in masked_series()) +
        "\nThen run:  --steps apply,t1w,coreg")


def step_apply(args):
    for name in masked_series():
        mean, mask, out = nii(f"{name}_mean"), nii(f"{name}_mean_mask"), nii(f"{name}_mean_brain")
        require(mean, mask)
        run(["fslmaths", mask, "-bin", mask])
        run(["fslmaths", mean, "-mas", mask, out])


# --------------------------------------------------------------------------------------
# Step 3: T1-weighted EPI from the inverted / non-inverted ratio
# --------------------------------------------------------------------------------------
def step_t1w(args):
    den_name = T1W_DENOMINATOR
    num, den, mask = nii("ir7_mean"), nii(f"{den_name}_mean"), nii(f"{den_name}_mean_mask")
    out = nii("t1w_brain")
    require(num, den, mask)
    if done(out, overwrite=args.overwrite):
        return
    log(f"T1w ratio: ir7 dark / {den_name}")

    # 3a. Did the head move between numerator and denominator?
    mat = OUT_DIR / f"ir7_to_{den_name}.mat"
    run(["flirt", "-in", num, "-ref", den, "-refweight", mask, "-dof", "6",
         "-cost", "normmi", "-nosearch", "-omat", mat])
    moved = rms_mm(mat, den)
    num_al = nii("ir7_mean_al")
    if moved > IR_MOTION_THRESH_MM:
        log(f"ir7 vs {den_name}: RMS displacement {moved:.3f} mm > {IR_MOTION_THRESH_MM} mm, "
            "realigning ir7")
        run(["flirt", "-in", num, "-ref", den, "-applyxfm", "-init", mat,
             "-interp", "spline", "-out", num_al])
    else:
        log(f"ir7 vs {den_name}: RMS displacement {moved:.3f} mm, no realignment needed")
        run(["imcp", num, num_al])

    # 3b. Ratio, masked, with extreme edge values clipped
    ratio = nii("t1w_ratio")
    run(["fslmaths", num_al, "-div", den, "-mas", mask, "-thr", "0", "-min", "1.5", ratio])

    # 3c. Optional contrast flip (if white matter comes out DARKER than gray matter)
    if args.flip_contrast:
        p99 = run(["fslstats", ratio, "-k", mask, "-P", "99"]).stdout.strip()
        run(["fslmaths", ratio, "-mul", "-1", "-add", p99, "-thr", "0", "-mas", mask, out])
        log(f"Contrast flipped: t1w_brain = {p99} - ratio")
    else:
        run(["imcp", ratio, out])

    log("CHECK t1w_brain: white matter should be brighter than gray matter, CSF darkest "
        "(FreeSurfer expects T1w contrast). If white matter is dark, rerun with "
        "--steps t1w --flip-contrast --overwrite.  View: fsleyes " + str(out))

# --------------------------------------------------------------------------------------
# Step 4: coregistration candidates (IR-EPI -> mean functional)
# --------------------------------------------------------------------------------------
def qc_png(func, img, name):
    """Edges of the functional mean (red) on the candidate, mid-slices in 3 planes."""
    run(["slicer", img, func, "-a", COREG_DIR / f"{name}_qc.png"], fatal=False)


def step_coreg(args):
    func, t1w = nii("func_AP_mean_brain"), nii("t1w_brain")
    epib = nii(f"{T1W_DENOMINATOR}_mean_brain")
    require(func, epib, t1w)
    COREG_DIR.mkdir(exist_ok=True)
    results = {}

    def finish_fslmat(name, mat):
        out = nii(f"{name}_in_func", COREG_DIR)
        run(["flirt", "-in", t1w, "-ref", func, "-applyxfm", "-init", mat,
             "-interp", "spline", "-out", out])
        qc_png(func, out, name)
        results[name] = rms_mm(mat, t1w)

    # (a) header only: same voxel grid, shim and slab, so scanner coordinates may already be best
    shutil.copy(identity_mat(), COREG_DIR / "header.mat")
    finish_fslmat("header", COREG_DIR / "header.mat")

    # (b) mri_robust_register, robust cost, using the bright (non-inverted) EPI image of the T1w
    #     denominator: contrast close to the functional mean, same scan and grid as the T1w
    #     image, so the transform carries over to t1w
    lta = COREG_DIR / "robust_epi.lta"
    if run(["mri_robust_register", "--mov", epib, "--dst", func, "--lta", lta,
            "--satit", "--iscale"], fatal=False):
        run(["lta_convert", "--inlta", lta, "--outfsl", COREG_DIR / "robust_epi.mat",
             "--src", epib, "--trg", func])
        finish_fslmat("robust_epi", COREG_DIR / "robust_epi.mat")

    # (c) mri_robust_register, NMI cost, T1w directly (the paper's second choice)
    lta = COREG_DIR / "robust_nmi_t1w.lta"
    if run(["mri_robust_register", "--mov", t1w, "--dst", func, "--lta", lta,
            "--cost", "NMI"], fatal=False):
        run(["lta_convert", "--inlta", lta, "--outfsl", COREG_DIR / "robust_nmi_t1w.mat",
             "--src", t1w, "--trg", func])
        finish_fslmat("robust_nmi_t1w", COREG_DIR / "robust_nmi_t1w.mat")

    # (d) FLIRT, normalized mutual information, small search around the header alignment
    mat = COREG_DIR / "flirt_nmi_t1w.mat"
    if run(["flirt", "-in", t1w, "-ref", func, "-dof", "6", "-cost", "normmi",
            "-nosearch", "-omat", mat], fatal=False):
        finish_fslmat("flirt_nmi_t1w", mat)

    # (e) AFNI 3dAllineate, NMI (the paper's third choice)
    if shutil.which("3dAllineate"):
        out = nii("afni_nmi_t1w_in_func", COREG_DIR)
        if run(["3dAllineate", "-overwrite", "-base", func, "-source", t1w,
                "-cost", "nmi", "-warp", "shift_rotate", "-final", "wsinc5",
                "-1Dmatrix_save", COREG_DIR / "afni_nmi_t1w.aff12.1D",
                "-prefix", out], fatal=False):
            qc_png(func, out, "afni_nmi_t1w")
            results["afni_nmi_t1w"] = float("nan")

    log("Coregistration candidates (RMS displacement from header alignment, mm; "
        "large values with identical grids are suspicious):")
    for name, mm in results.items():
        log(f"  {name:16s} {mm:6.3f}" if mm == mm else f"  {name:16s}   n/a (AFNI)")
    log("Inspect each: fsleyes " + str(func) + " " +
        " ".join(str(nii(f'{n}_in_func', COREG_DIR)) for n in results) + " &")
    log("Judge by eye along ventral occipital cortex (color-selective region) and brain edges, "
        "then run:  --steps finalize --choose <name>")


def step_finalize(args):
    func, t1w = nii("func_AP_mean_brain"), nii("t1w_brain")
    final = nii("t1w_in_func")
    if not args.choose:
        sys.exit("Use --choose <candidate> (or --choose manual --manual-mat FILE).")
    if args.choose == "manual":
        if not args.manual_mat or not Path(args.manual_mat).exists():
            sys.exit("--choose manual needs --manual-mat pointing to an FSL matrix "
                     "(e.g. saved from the fsleyes Nudge tool).")
        mat = Path(args.manual_mat)
        run(["flirt", "-in", t1w, "-ref", func, "-applyxfm", "-init", mat,
             "-interp", "spline", "-out", final])
        shutil.copy(mat, OUT_DIR / "t1w_to_func.mat")
    elif args.choose in CANDIDATES_FSLMAT:
        require(nii(f"{args.choose}_in_func", COREG_DIR))
        run(["imcp", nii(f"{args.choose}_in_func", COREG_DIR), final])
        shutil.copy(COREG_DIR / f"{args.choose}.mat", OUT_DIR / "t1w_to_func.mat")
    elif args.choose in CANDIDATES_AFNI:
        require(nii(f"{args.choose}_in_func", COREG_DIR))
        run(["imcp", nii(f"{args.choose}_in_func", COREG_DIR), final])
        shutil.copy(COREG_DIR / f"{args.choose}.aff12.1D", OUT_DIR / "t1w_to_func.aff12.1D")
    else:
        sys.exit("Unknown candidate. Choose from: " +
                 ", ".join(CANDIDATES_FSLMAT + CANDIDATES_AFNI + ["manual"]))
    log(f"Final: {final.name} (from '{args.choose}'). This is the anatomy in functional space "
        "for segmentation and surface reconstruction.")


# --------------------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------------------
STEPS = {"check_split": step_check_split, "split": step_split, "mc": step_mc, "strip": step_strip, "apply": step_apply,
         "t1w": step_t1w, "coreg": step_coreg, "finalize": step_finalize}


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--steps", default="split,mc,strip",
                   help="comma-separated steps from: " + ",".join(STEPS))
    p.add_argument("--func-strip", choices=["synthstrip", "automask"], default="synthstrip",
                   help="skull removal for the mean functional (default: synthstrip)")
    p.add_argument("--clfrac", type=float, default=0.5,
                   help="3dAutomask -clfrac (lower = larger mask); tune per subject")
    p.add_argument("--flip-contrast", action="store_true",
                   help="step t1w: invert the ratio if white matter comes out dark")
    p.add_argument("--choose", help="step finalize: candidate name, or 'manual'")
    p.add_argument("--manual-mat", help="step finalize: FSL matrix for --choose manual")
    p.add_argument("--overwrite", action="store_true", help="redo steps whose outputs exist")
    args = p.parse_args()

    steps = [s.strip() for s in args.steps.split(",") if s.strip()]
    unknown = [s for s in steps if s not in STEPS]
    if unknown:
        sys.exit("Unknown step(s): " + ", ".join(unknown))

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    os.environ["FSLOUTPUTTYPE"] = "NIFTI_GZ"
    check_tools(["fslmerge", "fslval", "fslmaths", "fslstats", "fslselectvols", "mcflirt",
                 "fsl_tsplot", "flirt", "rmsdiff", "slicer", "imcp", "immv", "imrm",
                 "mri_synthstrip", "mri_robust_register",
                 "lta_convert"])
    for key, path in RAW.items():
        if not path.exists():
            sys.exit(f"Input not found ({key}): {path}")

    log(f"=== {SUBJECT}: steps {steps} ===")
    for s in steps:
        log(f"--- step {s} ---")
        STEPS[s](args)


if __name__ == "__main__":
    main()
