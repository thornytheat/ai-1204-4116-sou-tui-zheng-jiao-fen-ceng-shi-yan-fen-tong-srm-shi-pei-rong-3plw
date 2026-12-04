"""Pure cross-version attribution adjudication for a sliding monitor window.

The adjudicator has no database access: it receives the immutable version
history of one layer and the windowed exposures, resolves every exposure to the
config version that was effective at its timestamp (honouring explicit
``config_version`` tags and the half-open schedule), and produces an
:class:`CrossVersionAdjudication` whose ``chosen_caliber`` is the system ruling
with machine- and human-readable basis.

Ruling policy (the "跨版归因口径" decision):

1. Always compute three evidence streams:
   - per-version segmented SRM (caliber A, immune to ratio updates but
     underpowered for a freshly switched thin segment);
   - segment-adjusted pooled SRM (caliber B*, the governing primary):
     expected counts ``E_a = sum_v n_v * p_{v,a}`` — the折算 blended expected
     share uses each version's *actual segment traffic*, so a legitimate配比
     change never creates a mismatch;
   - naive current-version pooled SRM (caliber B): all samples vs the current
     version ratios — kept as a diagnostic that proves the cutover false-alarm
     artifact.
2. Clean window (no cutover inside the boundary guard zone, all segments thick,
   exact attribution): the adjusted pooled caliber governs and its significant
   signal trips.
3. Boundary-risk window (cutover near a window edge, thin segment, unattributed
   or tag-mismatched exposures): the gate falls back to the conservative
   segmented caliber. A trip requires the inspected/current version segment to
   independently confirm the anomaly (ordinary SRM, or instant critical
   zero-exposure/leak); otherwise the window is ruled ``HOLD`` and the next
   window must confirm — preventing 切流边界误回切 while retaining the pooled
   evidence in the report.
4. A future scheduled version whose half-open window starts at/after the
   monitor window end is excluded from attribution and from the inspected
   version; it can never preempt the layer currently under inspection.
"""

from __future__ import annotations

from typing import Any, Iterable, Sequence

from ortho_layer_breaker.core.exp_state_db import canonical_json_digest
from ortho_layer_breaker.cross_version_attribution.contracts import (
    BASIS_ADJUSTED_POOLED_HEALTHY,
    BASIS_ADJUSTED_POOLED_SIGNIFICANT,
    BASIS_BELOW_MIN_SAMPLE,
    BASIS_BOUNDARY_GATE_SEGMENT_CONFIRMED,
    BASIS_BOUNDARY_HOLD,
    BASIS_CALIBER_RULING,
    BASIS_CRITICAL_SEGMENT_CONFIRMS,
    BASIS_CUTOVER_NEAR_EDGE,
    BASIS_FUTURE_SCHEDULE_EXCLUDED,
    BASIS_NAIVE_RATIO_WOULD_FALSE_TRIP,
    BASIS_NO_BOUNDARY_RISK,
    BASIS_NO_EXPOSURE,
    BASIS_RATIO_SHIFT_EXPLAINED,
    BASIS_SEGMENT_LOCAL_ANOMALY,
    BASIS_THIN_VERSION_SEGMENT,
    BASIS_UNATTRIBUTED_EXPOSURES,
    BASIS_VERSION_TAG_MISMATCH,
    CALIBER_SEGMENT_ADJUSTED_POOLED,
    CALIBER_SLIDING_NAIVE_CURRENT,
    CALIBER_VERSION_SEGMENTED,
    DECISION_HOLD,
    DECISION_INSUFFICIENT,
    DECISION_NO_ANOMALY,
    DECISION_TRIP,
    AdjudicationBasis,
    CrossVersionAdjudication,
    CrossVersionWindowRequest,
    FutureVersionExclusion,
    VersionSegmentEvidence,
    WindowExposure,
)
from ortho_layer_breaker.layer_config_registry.contracts import (
    LayerConfigVersion,
    LayerScheduleWindow,
)
from ortho_layer_breaker.srm_chisq_monitor.contracts import (
    ArmObservation,
    SrmCheckRequest,
    SrmThresholdPolicy,
)
from ortho_layer_breaker.srm_chisq_monitor.chisq_goodness_evaluator import (
    evaluate_chi_square_srm,
)

CRITICAL_STATUSES = {"CRITICAL_ZERO_EXPOSURE", "UNEXPECTED_ARM_LEAK"}
SIGNAL_STATUSES = {"SRM_DETECTED", "CRITICAL_ZERO_EXPOSURE", "UNEXPECTED_ARM_LEAK"}


def _segment_policy(policy: Any) -> SrmThresholdPolicy:
    return SrmThresholdPolicy(
        alpha=float(policy.alpha),
        min_sample_size=int(policy.segment_min_sample_size),
        flag_zero_exposure_critical=True,
    )


def _pooled_policy(policy: Any) -> SrmThresholdPolicy:
    return SrmThresholdPolicy(
        alpha=float(policy.alpha),
        min_sample_size=int(policy.pooled_min_sample_size),
        flag_zero_exposure_critical=True,
    )


def _evaluate_counts(
    layer_id: str,
    arm_ids: Sequence[str],
    expected_ratios: dict[str, float],
    observed_counts: dict[str, int],
    policy: SrmThresholdPolicy,
    evaluated_ts: int,
):
    observations = tuple(
        ArmObservation(
            arm_id=arm_id,
            expected_ratio=float(expected_ratios.get(arm_id, 0.0)),
            observed_count=int(observed_counts.get(arm_id, 0)),
        )
        for arm_id in arm_ids
    )
    request = SrmCheckRequest(
        layer_id=layer_id,
        observations=observations,
        policy=policy,
        evaluated_ts=evaluated_ts,
    )
    return evaluate_chi_square_srm(request)


def _resolve_version_for_ts(
    versions: Sequence[LayerConfigVersion], ts: int
) -> LayerConfigVersion | None:
    """Resolve the unique effective version at ``ts`` under half-open windows.

    The schedule guard guarantees non-overlap for published windows except for
    rollback copies that deliberately reuse the source window; for those the
    newest version (the fallback) wins for untagged traffic.
    """
    candidates = [v for v in versions if v.schedule_window().contains(ts)]
    if not candidates:
        return None
    return max(candidates, key=lambda v: (v.version, v.created_ts))


def adjudicate_cross_version(
    request: CrossVersionWindowRequest,
    versions: Sequence[LayerConfigVersion],
) -> CrossVersionAdjudication:
    """Run the cross-version caliber ruling for one monitor window."""
    request.validate()
    policy = request.policy
    ws, we = request.window_start, request.window_end
    eval_ts = we
    versions_by_number = {v.version: v for v in versions}

    # ------------------------------------------------- 1. filter & attribute
    inside_exposures: list[WindowExposure] = []
    outside_window_count = 0
    for exposure in request.exposures:
        if ws <= exposure.expose_ts < we:
            inside_exposures.append(exposure)
        else:
            outside_window_count += int(exposure.count)

    # version_number -> arm -> count
    segment_counts: dict[int, dict[str, int]] = {}
    unattributed_count = 0
    tag_mismatch_count = 0

    for exposure in inside_exposures:
        resolved: LayerConfigVersion | None = None
        if exposure.config_version is not None:
            tagged = versions_by_number.get(int(exposure.config_version))
            if tagged is not None and tagged.schedule_window().contains(exposure.expose_ts):
                resolved = tagged
            else:
                # Explicit tag is unknown or its schedule does not cover the ts:
                # do not silently trust it; count the discrepancy and re-resolve.
                tag_mismatch_count += int(exposure.count)
        if resolved is None:
            resolved = _resolve_version_for_ts(versions, exposure.expose_ts)
        if resolved is None:
            unattributed_count += int(exposure.count)
            continue
        arm_map = segment_counts.setdefault(resolved.version, {})
        arm_map[exposure.arm_id] = arm_map.get(exposure.arm_id, 0) + int(exposure.count)

    # --------------------------------------- 2. timeline slices & exclusions
    window_slice = LayerScheduleWindow(ws, we)
    intersecting: list[LayerConfigVersion] = []
    future_excluded: list[FutureVersionExclusion] = []
    for version in sorted(versions, key=lambda v: v.version):
        window = version.schedule_window()
        if window.overlaps(window_slice):
            intersecting.append(version)
        elif version.effective_from >= we:
            future_excluded.append(
                FutureVersionExclusion(
                    version=version.version,
                    status=version.status,
                    effective_from=version.effective_from,
                    effective_to=version.effective_to,
                    config_hash=version.config_hash,
                )
            )

    # Every intersecting version is presented as a segment (zero-volume segments
    # remain visible evidence); ordering follows version number.
    segmented_versions = sorted(intersecting, key=lambda v: v.version)

    all_arm_ids: list[str] = []
    seen_arms: set[str] = set()
    for version in segmented_versions:
        for arm in version.arms:
            if arm.arm_id not in seen_arms:
                seen_arms.add(arm.arm_id)
                all_arm_ids.append(arm.arm_id)
        for arm_id in segment_counts.get(version.version, {}):
            if arm_id not in seen_arms:
                seen_arms.add(arm_id)
                all_arm_ids.append(arm_id)
    all_arm_ids.sort()

    total_exposures = sum(sum(counts.values()) for counts in segment_counts.values())

    # --------------------------- 3. inspected/current version for the window
    as_of = request.as_of()
    containing_as_of = [
        v for v in segmented_versions if v.effective_from <= as_of < v.effective_to
    ]
    if containing_as_of:
        inspected = max(containing_as_of, key=lambda v: v.version)
    elif segmented_versions:
        # Half-open edge: as_of == window_end and a cutover starts exactly there;
        # the version actually serving the window is the last intersecting one.
        inspected = max(
            segmented_versions,
            key=lambda v: (min(we, v.effective_to), v.version),
        )
    else:
        inspected = None

    # ------------------------------------------------- 4. per-version reports
    seg_policy = _segment_policy(policy)
    segments: list[VersionSegmentEvidence] = []
    for version in segmented_versions:
        counts = dict(segment_counts.get(version.version, {}))
        seg_total = sum(counts.values())
        seg_window_start = max(ws, version.effective_from)
        seg_window_end = min(we, version.effective_to)
        expected = version.expected_ratios()
        report = None
        if seg_total > 0:
            report = _evaluate_counts(
                request.layer_id,
                all_arm_ids,
                expected,
                counts,
                seg_policy,
                eval_ts,
            )
        segments.append(
            VersionSegmentEvidence(
                version=version.version,
                config_hash=version.config_hash,
                status=version.status,
                effective_from=version.effective_from,
                effective_to=version.effective_to,
                segment_start=seg_window_start,
                segment_end=seg_window_end,
                duration_sec=max(0, seg_window_end - seg_window_start),
                exposure_count=seg_total,
                exposure_share=(seg_total / total_exposures) if total_exposures else 0.0,
                counts=counts,
                expected_ratios=expected,
                is_inspected_current=(inspected is not None and inspected.version == version.version),
                report=report,
            )
        )

    # ----------------------- 5. segment-adjusted pooled expected proportions
    blended_expected: dict[str, float] = {arm: 0.0 for arm in all_arm_ids}
    pooled_observed: dict[str, int] = {arm: 0 for arm in all_arm_ids}
    for seg in segments:
        if seg.exposure_count <= 0 or total_exposures <= 0:
            continue
        weight = seg.exposure_count / total_exposures
        for arm_id in all_arm_ids:
            blended_expected[arm_id] += weight * float(seg.expected_ratios.get(arm_id, 0.0))
            pooled_observed[arm_id] += int(seg.counts.get(arm_id, 0))

    adjusted_report = _evaluate_counts(
        request.layer_id,
        all_arm_ids,
        blended_expected,
        pooled_observed,
        _pooled_policy(policy),
        eval_ts,
    ) if total_exposures > 0 else _empty_window_report(request.layer_id, eval_ts, policy)

    # ----------------------------- 6. naive current-ratio pooled diagnostic
    naive_report = None
    if inspected is not None and total_exposures > 0:
        naive_report = _evaluate_counts(
            request.layer_id,
            all_arm_ids,
            inspected.expected_ratios(),
            pooled_observed,
            _pooled_policy(policy),
            eval_ts,
        )

    # ------------------------------------------------------- 7. boundary risk
    cutover_points = tuple(
        sorted(
            {
                v.effective_from
                for v in segmented_versions
                if ws < v.effective_from < we
            }
        )
    )
    boundary_reasons: list[str] = []
    boundary_evidence: list[dict[str, Any]] = []
    for cutover in cutover_points:
        distance_to_edge = min(cutover - ws, we - cutover)
        if distance_to_edge < int(policy.boundary_guard_sec):
            boundary_reasons.append(BASIS_CUTOVER_NEAR_EDGE)
            boundary_evidence.append(
                {
                    "code": BASIS_CUTOVER_NEAR_EDGE,
                    "cutover_ts": cutover,
                    "distance_to_window_edge_sec": distance_to_edge,
                    "boundary_guard_sec": int(policy.boundary_guard_sec),
                }
            )
    for seg in segments:
        if seg.exposure_count == 0:
            continue
        thin_by_samples = seg.exposure_count < int(policy.segment_min_sample_size)
        thin_by_share = seg.exposure_share < float(policy.min_segment_share)
        if thin_by_samples or thin_by_share:
            boundary_reasons.append(BASIS_THIN_VERSION_SEGMENT)
            boundary_evidence.append(
                {
                    "code": BASIS_THIN_VERSION_SEGMENT,
                    "version": seg.version,
                    "exposure_count": seg.exposure_count,
                    "exposure_share": round(seg.exposure_share, 6),
                    "segment_min_sample_size": int(policy.segment_min_sample_size),
                    "min_segment_share": float(policy.min_segment_share),
                }
            )
    if unattributed_count > 0:
        boundary_reasons.append(BASIS_UNATTRIBUTED_EXPOSURES)
        boundary_evidence.append(
            {"code": BASIS_UNATTRIBUTED_EXPOSURES, "count": unattributed_count}
        )
    if tag_mismatch_count > 0:
        boundary_reasons.append(BASIS_VERSION_TAG_MISMATCH)
        boundary_evidence.append(
            {"code": BASIS_VERSION_TAG_MISMATCH, "count": tag_mismatch_count}
        )
    boundary_risk = bool(boundary_reasons) and bool(policy.enable_boundary_gate)

    current_segment = next(
        (seg for seg in segments if seg.is_inspected_current), None
    )
    current_confirmed = bool(
        current_segment is not None
        and current_segment.report is not None
        and current_segment.report.srm_detected
    )
    current_critical = bool(
        current_segment is not None
        and current_segment.report is not None
        and current_segment.report.status in CRITICAL_STATUSES
        and current_segment.report.srm_detected
    )
    any_segment_critical = any(
        seg.report is not None
        and seg.report.status in CRITICAL_STATUSES
        and seg.report.srm_detected
        for seg in segments
    )

    # ------------------------------------------------------------- 8. ruling
    basis: list[AdjudicationBasis] = []
    basis.append(
        AdjudicationBasis(
            code=BASIS_CALIBER_RULING,
            message=(
                "系统裁定以『跨版分段折算池化』(SEGMENT_ADJUSTED_POOLED) 为主口径："
                "曝光按生效配置版本切分，期望占比按各版本实际样本份额折算 "
                "E_a=Σ n_v·p_v,a，既消除换版配比偏移，又保留滑窗 pooled 灵敏度；"
                "边界归因风险升高时回退『按版本切分单独核验』保守口径并要求当前版段独立确认。"
            ),
            evidence={
                "primary_caliber": CALIBER_SEGMENT_ADJUSTED_POOLED,
                "conservative_caliber": CALIBER_VERSION_SEGMENTED,
                "diagnostic_caliber": CALIBER_SLIDING_NAIVE_CURRENT,
                "alpha": policy.alpha,
                "boundary_guard_sec": policy.boundary_guard_sec,
            },
        )
    )
    if future_excluded:
        inspected_label = f"v{inspected.version}" if inspected is not None else "None"
        basis.append(
            AdjudicationBasis(
                code=BASIS_FUTURE_SCHEDULE_EXCLUDED,
                message=(
                    f"窗口 [{ws}, {we}) 内受检版本由窗口时刻裁定为 {inspected_label}；"
                    f"{len(future_excluded)} 个未来排期版本的生效窗起点不早于 window_end，"
                    "不参与本窗归因，也不抢占当前层受检。"
                ),
                evidence={
                    "inspected_version": inspected.version if inspected else None,
                    "excluded_versions": [item.version for item in future_excluded],
                },
            )
        )

    naive_false_alarm = bool(
        naive_report is not None
        and naive_report.srm_detected
        and not adjusted_report.srm_detected
    )

    decision = DECISION_NO_ANOMALY
    chosen_caliber = CALIBER_SEGMENT_ADJUSTED_POOLED
    trip_recommended = False

    if total_exposures == 0 or adjusted_report.status in {"ZERO_TRAFFIC", "EMPTY_CONFIG"}:
        decision = DECISION_INSUFFICIENT
        chosen_caliber = CALIBER_SEGMENT_ADJUSTED_POOLED
        basis.append(
            AdjudicationBasis(
                code=BASIS_NO_EXPOSURE,
                message="监测窗内无有效曝光，跨版核验安全返回 INSUFFICIENT，不触发熔断。",
                evidence={"total_exposures": total_exposures, "adjusted_status": adjusted_report.status},
            )
        )
    elif adjusted_report.status == "INSUFFICIENT_SAMPLE":
        decision = DECISION_INSUFFICIENT
        basis.append(
            AdjudicationBasis(
                code=BASIS_BELOW_MIN_SAMPLE,
                message=(
                    f"折算池化样本 {adjusted_report.total_observed} 低于 "
                    f"pooled_min_sample_size={policy.pooled_min_sample_size}，证据不足，不触发熔断。"
                ),
                evidence={
                    "total_observed": adjusted_report.total_observed,
                    "min_sample_size": policy.pooled_min_sample_size,
                    "adjusted_chi2": round(adjusted_report.chi2_stat, 6),
                    "adjusted_p": adjusted_report.p_value,
                },
            )
        )
    elif not adjusted_report.srm_detected and not any_segment_critical:
        decision = DECISION_NO_ANOMALY
        chosen_caliber = CALIBER_SEGMENT_ADJUSTED_POOLED
        basis.append(
            AdjudicationBasis(
                code=BASIS_ADJUSTED_POOLED_HEALTHY,
                message=(
                    f"跨版折算池化核验通过（status={adjusted_report.status}, "
                    f"chi2={adjusted_report.chi2_stat:.4f}, p={adjusted_report.p_value:.3g}），"
                    "窗内配比调整已被分段期望吸收，未发现真实分流缺陷。"
                ),
                evidence={
                    "adjusted_status": adjusted_report.status,
                    "chi2_stat": round(adjusted_report.chi2_stat, 6),
                    "p_value": adjusted_report.p_value,
                    "alpha": policy.alpha,
                },
            )
        )
        if naive_false_alarm:
            basis.append(
                AdjudicationBasis(
                    code=BASIS_NAIVE_RATIO_WOULD_FALSE_TRIP,
                    message=(
                        "若沿滑窗混合全部样本并按当前版期望占比核验，将得到显著 SRM；"
                        "该信号完全由跨版配比差异解释，属切流边界换版误报，系统不予采纳。"
                    ),
                    evidence={
                        "naive_status": naive_report.status,
                        "naive_chi2": round(naive_report.chi2_stat, 6),
                        "naive_p": naive_report.p_value,
                        "adjusted_chi2": round(adjusted_report.chi2_stat, 6),
                        "adjusted_p": adjusted_report.p_value,
                    },
                )
            )
            basis.append(
                AdjudicationBasis(
                    code=BASIS_RATIO_SHIFT_EXPLAINED,
                    message="配比调整跨窗造成的样本分布偏移已由分段折算口径消除。",
                    evidence={
                        "segment_versions": [seg.version for seg in segments],
                        "segment_counts": {str(seg.version): seg.counts for seg in segments},
                        "blended_expected_ratios": {
                            k: round(v, 6) for k, v in blended_expected.items()
                        },
                    },
                )
            )
        for seg in segments:
            if seg.report is not None and seg.report.srm_detected and seg.report.status not in CRITICAL_STATUSES:
                basis.append(
                    AdjudicationBasis(
                        code=BASIS_SEGMENT_LOCAL_ANOMALY,
                        message=(
                            f"版本 v{seg.version} 分段核验存在局部 SRM 信号 "
                            f"(p={seg.report.p_value:.3g})，但折算池化未达显著；"
                            "记录为下一窗确认依据，本窗不单独熔断。"
                        ),
                        evidence={"version": seg.version, "p_value": seg.report.p_value},
                    )
                )
    else:
        # Anomaly signal exists in the adjusted pooled caliber or a critical segment.
        signal_evidence = {
            "adjusted_status": adjusted_report.status,
            "adjusted_chi2": round(adjusted_report.chi2_stat, 6),
            "adjusted_p": adjusted_report.p_value,
            "current_segment_version": inspected.version if inspected else None,
            "current_confirmed": current_confirmed,
            "current_critical": current_critical,
            "boundary_risk": boundary_risk,
        }
        if not boundary_risk:
            decision = DECISION_TRIP
            trip_recommended = True
            if adjusted_report.srm_detected:
                chosen_caliber = CALIBER_SEGMENT_ADJUSTED_POOLED
                basis.append(
                    AdjudicationBasis(
                        code=BASIS_ADJUSTED_POOLED_SIGNIFICANT,
                        message=(
                            f"跨版折算池化核验显著（status={adjusted_report.status}, "
                            f"chi2={adjusted_report.chi2_stat:.4f}, p={adjusted_report.p_value:.3g}<alpha={policy.alpha}），"
                            "且窗口无切流边界归因风险，折算口径可信，裁定熔断回切。"
                        ),
                        evidence=signal_evidence,
                    )
                )
            else:
                # Pooled adjustment diluted the localized defect, but a stable
                # segment itself carries the instant critical signal.
                chosen_caliber = CALIBER_VERSION_SEGMENTED
                critical_seg = next(
                    (seg for seg in segments if seg.report is not None and seg.report.status in CRITICAL_STATUSES and seg.report.srm_detected),
                    None,
                )
                basis.append(
                    AdjudicationBasis(
                        code=BASIS_CRITICAL_SEGMENT_CONFIRMS,
                        message=(
                            f"窗口无边界归因风险，但版本 v{critical_seg.version if critical_seg else '?'} 分段核验出现 "
                            f"{critical_seg.report.status if critical_seg and critical_seg.report else 'CRITICAL'} "
                            "硬性分流缺陷（零曝光/漏流），按即时熔断规则裁定回切。"
                        ),
                        evidence=signal_evidence,
                    )
                )
            basis.append(
                AdjudicationBasis(
                    code=BASIS_NO_BOUNDARY_RISK,
                    message="切流点远离窗口边缘、各版本段样本充足且版本归因完整，不存在边界误回切条件。",
                    evidence={
                        "cutover_points": list(cutover_points),
                        "segment_shares": {str(seg.version): round(seg.exposure_share, 6) for seg in segments},
                    },
                )
            )
        elif current_critical and policy.trip_on_critical_without_corroboration:
            decision = DECISION_TRIP
            trip_recommended = True
            chosen_caliber = CALIBER_VERSION_SEGMENTED
            basis.append(
                AdjudicationBasis(
                    code=BASIS_CRITICAL_SEGMENT_CONFIRMS,
                    message=(
                        f"边界风险窗内当前受检版本 v{inspected.version if inspected else None} "
                        f"出现 {current_segment.report.status} 硬性分流缺陷，按零曝光/漏流即时熔断规则裁定回切。"
                    ),
                    evidence=signal_evidence,
                )
            )
        elif current_confirmed:
            decision = DECISION_TRIP
            trip_recommended = True
            chosen_caliber = CALIBER_VERSION_SEGMENTED
            basis.append(
                AdjudicationBasis(
                    code=BASIS_BOUNDARY_GATE_SEGMENT_CONFIRMED,
                    message=(
                        "窗口存在切流边界归因风险，但当前受检版本段按其自身期望占比独立核验仍显著，"
                        "真实分流缺陷获得版本分段口径确认；系统在边界窗改以保守分段口径裁定熔断。"
                    ),
                    evidence=signal_evidence,
                )
            )
        else:
            decision = DECISION_HOLD
            trip_recommended = False
            chosen_caliber = CALIBER_VERSION_SEGMENTED
            basis.append(
                AdjudicationBasis(
                    code=BASIS_BOUNDARY_HOLD,
                    message=(
                        "折算池化虽报显著，但窗口处于切流边界保护带或存在薄段/归因缺口，"
                        "当前受检版本段未能独立确认；为避免切流边界误回切，本窗裁定 HOLD，"
                        "保留全部证据并要求下一窗（或当前版段样本补足后）复核。"
                    ),
                    evidence=signal_evidence,
                )
            )
        if boundary_evidence:
            for item in boundary_evidence:
                code = item.pop("code")
                basis.append(
                    AdjudicationBasis(
                        code=code,
                        message=f"边界归因风险证据：{code}",
                        evidence=item,
                    )
                )
        if naive_false_alarm and decision == DECISION_TRIP:
            basis.append(
                AdjudicationBasis(
                    code=BASIS_NAIVE_RATIO_WOULD_FALSE_TRIP,
                    message="朴素当前占比混合口径同样报警；本裁定基于折算/分段口径，而非换版后的单一期望。",
                    evidence={
                        "naive_status": naive_report.status,
                        "naive_p": naive_report.p_value,
                    },
                )
            )

    ruling_payload = {
        "layer_id": request.layer_id,
        "window_id": request.window_id,
        "window_start": ws,
        "window_end": we,
        "as_of_ts": as_of,
        "inspected_version": inspected.version if inspected else None,
        "chosen_caliber": chosen_caliber,
        "decision": decision,
        "trip_recommended": trip_recommended,
        "boundary_risk": boundary_risk,
        "cutover_points": list(cutover_points),
        "segment_versions": [seg.version for seg in segments],
        "segment_counts": {str(seg.version): seg.counts for seg in segments},
        "adjusted": {
            "status": adjusted_report.status,
            "chi2": round(adjusted_report.chi2_stat, 8),
            "p": adjusted_report.p_value,
        },
        "naive": (
            {"status": naive_report.status, "chi2": round(naive_report.chi2_stat, 8), "p": naive_report.p_value}
            if naive_report is not None
            else None
        ),
        "basis_codes": [item.code for item in basis],
        "future_excluded": [item.version for item in future_excluded],
        "counts": {
            "total_exposures": total_exposures,
            "outside_window": outside_window_count,
            "unattributed": unattributed_count,
            "tag_mismatch": tag_mismatch_count,
        },
    }
    adjudication_digest = canonical_json_digest(ruling_payload)

    return CrossVersionAdjudication(
        layer_id=request.layer_id,
        window_id=request.window_id,
        window_start=ws,
        window_end=we,
        as_of_ts=as_of,
        inspected_version=inspected.version if inspected else None,
        inspected_config_hash=inspected.config_hash if inspected else None,
        chosen_caliber=chosen_caliber,
        decision=decision,
        trip_recommended=trip_recommended,
        boundary_risk=boundary_risk,
        boundary_reasons=tuple(boundary_reasons),
        cutover_points=cutover_points,
        segments=tuple(segments),
        future_versions_excluded=tuple(future_excluded),
        adjusted_pooled_report=adjusted_report,
        naive_current_pooled_report=naive_report,
        basis=tuple(basis),
        total_exposures=total_exposures,
        outside_window_count=outside_window_count,
        unattributed_count=unattributed_count,
        version_tag_mismatch_count=tag_mismatch_count,
        adjudication_digest=adjudication_digest,
    )


def _empty_window_report(layer_id: str, evaluated_ts: int, policy: Any):
    """Build a safe zero-traffic report when the window has no attributed samples."""
    from ortho_layer_breaker.srm_chisq_monitor.contracts import SrmEvaluationReport

    return SrmEvaluationReport(
        layer_id=layer_id,
        status="ZERO_TRAFFIC",
        srm_detected=False,
        total_observed=0,
        degrees_of_freedom=0,
        chi2_stat=0.0,
        p_value=1.0,
        alpha=float(policy.alpha),
        zero_exposure_arms=(),
        unexpected_traffic_arms=(),
        arm_deviations=(),
        summary_reason="no attributed exposures inside cross-version monitor window",
        evaluated_ts=evaluated_ts,
    )
