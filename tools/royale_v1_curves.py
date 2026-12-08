"""Render the measured Royale v1 training and diagnostic figures from exported JSON."""
import argparse
import json
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.ticker import PercentFormatter
import numpy as np


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def panels():
    return plt.subplots(2,2,figsize=(12,8.2),layout="constrained")


def heading(ax,title,y=None):
    ax.set_title(title,loc="left",fontsize=13,pad=12,fontweight="bold")
    if y:
        ax.set_ylabel(y)
    ax.grid(axis="y",lw=.6,alpha=.24)
    ax.spines[["top","right"]].set_visible(False)
    ax.tick_params(labelsize=10)


def training(root,out):
    seeds=(401,647,983)
    colors=("#06716c","#b24937","#4a66aa")
    fig,axes=panels()
    a,b,c,d=axes.flat
    fig.suptitle("Royale v1  |  训练曲线与独立评测",fontsize=18,fontweight="bold")
    for seed,color in zip(seeds,colors):
        rows=load(root/"models"/f"bc-joint-{seed}.curve.json")
        x=[r["epoch"] for r in rows]
        for field,ls in (("train","--"),("validation","-")):
            a.plot(x,[r[field]["joint_nll"] for r in rows],color=color,ls=ls,
                   label=f"种子 {seed}" if field=="validation" else "_",lw=2)
        b.plot(x,[r["validation"]["predicted_play"] for r in rows],color=color,lw=2,label=str(seed))
    b.axhline(rows[0]["validation"]["observed_play"],color="#292929",ls=":",label="示范实测",lw=2)
    heading(a,"模仿损失  ·  实线验证，虚线训练","联合动作负对数似然（越低越好）")
    a.set_xlabel("加入全部 576 局后的训练轮次")
    a.legend(fontsize=9,ncol=3)
    heading(b,"等待与出牌的校准","每个决策时刻的出牌概率")
    b.set_xlabel("训练轮次")
    b.yaxis.set_major_formatter(PercentFormatter(1,1))
    b.legend(fontsize=9,ncol=4)
    lock=load(root/"test-lock.json")
    paths=[(["search-student",*[f"league-main-{i}" for i in (1,2,3)]],"独立策略",colors[0]),
           (["guided-search","guided-league-1","guided-league-2"],"Lily PPO 提议 + 重评分",colors[1])]
    for keys,name,color in paths:
        c.plot(range(len(keys)),[lock["development"][k]["macro"] for k in keys],"o-",lw=2.5,color=color,label=name)
    c.set_xticks(range(4),["联赛前","第 1 轮","第 2 轮","第 3 轮"])
    c.set_ylim(-.03,1)
    c.yaxis.set_major_formatter(PercentFormatter(1,0))
    heading(c,"同一套 32 局开发赛","平均得分")
    c.legend(fontsize=9)
    res=load(root/"results.json")
    keys=[lock["independent"],lock["guided"],"lily-il","lily-ppo"]
    labels=["独立策略","带强模型提议","原版 Lily IL","原版 Lily PPO"]
    for i,(opp,color,title) in enumerate(zip(("scripted","lily-il","lily-ppo"),colors,("规则陪练","Lily IL","Lily PPO"))):
        d.bar(np.arange(len(keys))+(i-1)*.23,[res["results"][k]["opponents"][opp]["score"] for k in keys],.22,color=color,label=title)
    d.set_xticks(range(len(keys)),labels,fontsize=9)
    d.set_ylim(0,1.14)
    d.yaxis.set_major_formatter(PercentFormatter(1,0))
    heading(d,"封存测试  ·  每个模型对每个对手 40 局","平均得分")
    d.legend(fontsize=9,ncol=3,loc="upper left")
    fig.savefig(out/"training-curves.png",dpi=160)
    plt.close(fig)


def diagnostic(root,out):
    cov=load(root/"diagnostics/coverage.json")
    study=load(root/"diagnostics/controlled-studies.json")
    diag=load(root/"diagnostics/results.json")
    fig,axes=panels()
    a,b,c,d=axes.flat
    fig.suptitle("陌生卡组  |  数据覆盖与能力瓶颈",fontsize=18,fontweight="bold")
    graph=cov["graph"]["expert"]
    exposures=[v[1] for v in graph["coverage_per_deck"].values()]
    n=np.arange(max(exposures)+1)
    a.bar(n,np.bincount(exposures,minlength=len(n)),color="#06716c")
    a.set_xticks(n)
    a.set_xlabel("每套训练卡组出现在多少个独立种子配对中")
    heading(a,"576 局高手示范  ·  换边两局合计一个配对","训练池中的卡组数")
    names=["基础卡","卡与形态","同套的两卡组合","非镜像对阵"]
    t=cov["set_counts"]["catalog"]
    e=cov["set_counts"]["expert"]
    nums=[(e[k],t[k]) for k in ("cards","forms","pairs")]+[(graph["nonmirror_pairs"],graph["possible_nonmirror"])]
    y=np.arange(4)
    b.barh(y,[a0/b0 for a0,b0 in nums],color=["#12847b","#12847b","#12847b","#b24937"])
    for k,(num,den) in enumerate(nums):
        ratio=num/den
        b.text(ratio-.025 if ratio>.48 else ratio+.024,k,f"{num:,} / {den:,}",va="center",
               ha="right" if ratio>.48 else "left",color="white" if ratio>.48 else "#303030",fontsize=10)
    b.set_yticks(y,names); b.invert_yaxis(); b.set_xlim(0,1.02)
    b.xaxis.set_major_formatter(PercentFormatter(1,0))
    heading(b,"示范覆盖  ·  前三项相对全目录，对阵相对训练池")
    vals=[diag["factorial_teacher_substitution"][k] for k in ("timing","card","tile")]+[diag["shaped_minus_terminal"]]
    for i,val in enumerate(vals):
        pt=val["mean"]*100
        lo,hi=np.asarray(val["stratified_paired_ci95"])*100
        c.plot([lo,hi],[i,i],color="#355966",lw=2.5)
        c.scatter([pt],[i],color="#b24937" if i<3 else "#06716c",s=50,zorder=3)
    c.axvline(0,color="grey",ls=":")
    c.set_yticks(range(4),["替换出牌时机","替换选卡／技能","替换条件落点","加塔血势能奖励"])
    c.invert_yaxis()
    heading(c,"同赛程干预  ·  配对 95% 区间")
    c.set_xlabel("对局得分差（百分点）")
    table=study["models"]
    groups=[("bc-joint","bc-jointwide","原宽","加宽"),("diversity-concentrated","diversity-broad","48 套","116 套")]
    for i,(k1,k2,l1,l2) in enumerate(groups):
        x=(3*i,3*i+1)
        for j,s in enumerate((401,647,983)):
            vals=[table[f"{k}-{s}"]["validation"]["joint_nll"] for k in (k1,k2)]
            d.plot(x,vals,"o-",color=("#06716c","#b24937","#4a66aa")[j],lw=2,label=str(s) if i==0 else "_")
    d.set_xticks([0,1,3,4],["42 万参数","133 万参数","48 套卡组","116 套卡组"])
    heading(d,"三种种子的受控训练  ·  线仅连接可比较条件","验证动作负对数似然（越低越好）")
    d.legend(ncol=3,fontsize=9)
    fig.savefig(out/"bottleneck.png",dpi=160)
    plt.close(fig)


if __name__=="__main__":
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root",type=Path,required=True)
    args=ap.parse_args()
    from matplotlib import font_manager
    path=Path("C:/Windows/Fonts/msyh.ttc")
    if path.exists():
        font_manager.fontManager.addfont(str(path))
        plt.rcParams["font.family"]=font_manager.FontProperties(fname=str(path)).get_name()
    else:
        plt.rcParams["font.family"]=["Noto Sans CJK SC","sans-serif"]
    plt.rcParams["axes.unicode_minus"]=False
    destination=args.root/"delivery"
    destination.mkdir(parents=True,exist_ok=True)
    training(args.root,destination)
    diagnostic(args.root,destination)
