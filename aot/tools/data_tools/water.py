# coding=utf-8
"""물 사용량 읽기 — `get_plot(detail='water_delivered')` 의 처리기(`measure.water_delivered`).

대상은 구획(`plot_id`/`plot_ids`) 또는 출력(`device_ids`)이다.

- 구획: 구획이 받은 물(`water_net_link.delivered_summary`) — 일지·[현황]과 같은 숫자.
- 출력: 그 밸브가 낸 물(`water_net_link.output_delivered_summary`) — 구획과 무관하게 담당 구역 전체다.
  작기가 끝나거나 구획을 지워도 밸브·배관·노즐이 지도에 있으면 답한다.

`get_plot(detail='water_estimate')`(켜기 전 사전 계산)도 여기 있다. 켤 Output 이 물을 대는 재배 중 구획이 없으면
밸브 담당 구역 전체로 답한다(`water_estimate.estimate_output`). 켜는 시간을 안 주면 1시간 — 시간당 물량이다.

`space.py` 가 크기 한도(`check_code_quality_ratchet.py`)에 걸려 여기로 나눴다.
"""
import logging

logger = logging.getLogger(__name__)

DEFAULT_DAYS = 7
#: 사전 계산에 켜는 시간을 안 주면 이만큼(1시간) — 답이 곧 시간당 물량이다.
DEFAULT_ESTIMATE_SECONDS = 3600


class WaterToolsMixin:

    @classmethod
    def _water_delivered(cls, plot_id, plot_ids, device_ids, recent_days):
        """구획을 주면 구획이 받은 물, 구획 없이 `device_ids` 만 주면 밸브가 낸 물."""
        days = recent_days if isinstance(recent_days, int) and recent_days > 0 else DEFAULT_DAYS
        if device_ids and not (plot_id or plot_ids):
            tokens, err = cls._targets_arg(None, device_ids, 'device_ids')
            one = lambda t: cls._water_delivered_output(t, days)       # noqa: E731
        else:
            tokens, err = cls._targets_arg(plot_id, plot_ids, 'plot_id')
            one = lambda t: cls._water_delivered_one(t, days)          # noqa: E731
        if err:
            return err
        return one(tokens[0]) if len(tokens) == 1 else cls._for_each_target(tokens, one)

    @classmethod
    def _water_delivered_one(cls, plot_id, days):
        """구획 하나가 최근 `days` 일 받은 물."""
        try:
            row, perr = cls._read_plot(plot_id)
            if perr:
                return perr
            from aot.utils import water_net_link
            return dict({"status": "success"}, **water_net_link.delivered_summary(row, days))
        except Exception as e:
            logger.exception("Error in get_plot water_delivered")
            return {"status": "error", "message": str(e)}

    @classmethod
    def _water_delivered_output(cls, token, days):
        """출력(밸브) 하나가 최근 `days` 일 낸 물 — 담당 구역 전체."""
        try:
            row, _kind, derr = cls._read_device(token, kinds=('output',))
            if derr:
                return derr
            from aot.utils import water_net_link
            return dict({"status": "success"}, **water_net_link.output_delivered_summary(row, days))
        except Exception as e:
            logger.exception("Error in get_plot water_delivered (output)")
            return {"status": "error", "message": str(e)}

    @classmethod
    def _water_estimate(cls, plot_id, plot_ids, device_ids, duration_seconds, duration_minutes):
        """`get_plot(detail='water_estimate')` — 켜기 전 물량 사전 계산(읽기 전용)."""
        from aot.utils import water_estimate as WE
        try:
            seconds = float(duration_seconds or 0) or float(duration_minutes or 0) * 60
            assumed = seconds <= 0              # "켜면 얼마나 나오나" — 시간을 안 주면 1시간(시간당 물량)으로 답한다
            if assumed:
                seconds = DEFAULT_ESTIMATE_SECONDS
            outs, ids = [], []
            if device_ids or not (plot_id or plot_ids):
                tokens, err = cls._targets_arg(None, device_ids, 'device_ids')
                if err:
                    return err
                for token in tokens:
                    row, _kind, derr = cls._read_device(token, kinds=('output',))
                    if derr:
                        return derr
                    outs.append(row)
                ids = [o.unique_id for o in outs]
            if plot_id or plot_ids:
                tokens, err = cls._targets_arg(plot_id, plot_ids, 'plot_id')
                if err:
                    return err
                pairs = []
                for token in tokens:
                    plot, perr = cls._read_plot(token)
                    if perr:
                        return perr
                    own = ids or list(WE.watering_outputs(plot))
                    if not ids and len(own) > 1:
                        return {"status": "error", "plot": plot.unique_id,
                                "message": "Several outputs water this plot; name the ones to run in device_ids.",
                                "outputs": own[:8]}
                    pairs.append((plot, own))
            else:
                pairs = WE.plots_for_outputs(ids)
                if not pairs:                                  # 재배 중인 구획이 없다 — 밸브 담당 구역 전체로 답한다
                    return cls._estimate_out([WE.estimate_output_or_error(o, seconds) for o in outs], assumed)
            results = [WE.estimate_or_error(plot, own, seconds) for plot, own in pairs]
            return cls._estimate_out(results, assumed)
        except WE.EstimateError as e:
            return {"status": "error", "message": str(e)}
        except Exception as e:
            logger.exception("Error in get_plot water_estimate")
            return {"status": "error", "message": str(e)}

    @staticmethod
    def _estimate_out(results, assumed):
        """결과 하나면 그대로, 여럿이면 묶는다. 시간을 가정했으면 그렇다고 적는다(시간당 물량으로 읽으라는 뜻)."""
        if assumed:
            for r in results:
                if r.get('status') == 'success':
                    r['duration_assumed'] = '1h'
        return results[0] if len(results) == 1 else {"count": len(results), "results": results}
