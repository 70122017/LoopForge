---
name: route-claim
description: 按虚构单位的本地规则分派报销单。
---
只按本单位下列顺序判定，命中第一条即停止，不补充常识或行业规则。
已撤销或撤回的整笔申请归档。其余缺少有效发票则退补，有有效发票则受理。
只输出 JSON 对象，且仅含 route 和 amount 两项。route 取 ready（受理）、supply（退补）、review（转专岗）、archive（归档）。amount 为题面给出的本次人民币申报金额整数，所有去向均照录，不做汇率换算。
